from __future__ import annotations

import asyncio
import json
import secrets
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.colab_cli import ColabBackend, RemoteSessionInfo
from app.config import DEFAULT_GPU_BURN_RATES
from app.database import Database
from app.proxy import AutoWakeProxyManager
from app.remote_payload import build_remote_agent_script
from app.ssh_manager import SSHKeyManager


def allocate_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class ActiveSession:
    session_id: str
    profile_id: str
    colab_session_name: str
    gpu_type: str
    high_mem: bool
    status: str  # PROVISIONING | TUNNEL_WAIT | READY | SAVING_CACHE | STOPPING | ERROR
    started_at: float
    last_activity_at: float
    internal_service_tunnel_port: int
    internal_control_tunnel_port: int
    control_secret: str
    mode: str
    ready_at: float | None = None
    balance_start_cu: float | None = None
    requests_served: int = 0
    active_connections: int = 0
    cache_root: str = ""
    gdrive_mounted: bool = False
    models_status: dict[str, Any] = field(default_factory=dict)
    gpu_telemetry: dict[str, Any] = field(default_factory=dict)
    last_error: str | None = None

    def to_dict(self, idle_ttl_sec: int, max_runtime_sec: int) -> dict[str, Any]:
        now = time.time()
        idle_elapsed = 0.0 if self.active_connections > 0 else max(0.0, now - self.last_activity_at)
        uptime = max(0.0, now - self.started_at)
        burn_rate = DEFAULT_GPU_BURN_RATES.get(self.gpu_type, 2.0)
        return {
            "session_id": self.session_id,
            "profile_id": self.profile_id,
            "colab_session_name": self.colab_session_name,
            "gpu_type": self.gpu_type,
            "high_mem": self.high_mem,
            "status": self.status,
            "mode": self.mode,
            "started_at": self.started_at,
            "ready_at": self.ready_at,
            "uptime_sec": round(uptime, 1),
            "idle_elapsed_sec": round(idle_elapsed, 1),
            "idle_remaining_sec": max(0, int(idle_ttl_sec - idle_elapsed)) if self.status == "READY" else None,
            "runtime_remaining_sec": max(0, int(max_runtime_sec - uptime)),
            "internal_service_tunnel_port": self.internal_service_tunnel_port,
            "requests_served": self.requests_served,
            "active_connections": self.active_connections,
            "estimated_live_spent_cu": round((uptime / 3600.0) * burn_rate, 3),
            "cache_root": self.cache_root,
            "gdrive_mounted": self.gdrive_mounted,
            "models_status": self.models_status,
            "gpu_telemetry": self.gpu_telemetry,
            "last_error": self.last_error,
        }


class GPUOrchestrator:
    """
    Central coordinator managing:
    - On-demand Colab GPU provisioning with fallback chains (`L4 -> T4`)
    - Reverse SSH tunnel health verification & Dead Man's Switch heartbeats
    - Idle TTL auto-shutdown with pre-stop Google Drive cache persistence
    - Compute Units balance tracking, daily burn limit, & reserve circuit breaker
    - Zombie Colab session detection & cleanup
    """

    def __init__(self, db: Database | None = None) -> None:
        self.db = db or Database()
        self.ssh_keys = SSHKeyManager()
        self.backend = ColabBackend(self.db.get_settings)
        self.proxy = AutoWakeProxyManager(self)

        self._active_sessions: dict[str, ActiveSession] = {}
        self._profile_locks: dict[str, asyncio.Lock] = {}
        self._zombies: list[RemoteSessionInfo] = []
        self._bg_tasks: list[asyncio.Task[Any]] = []
        self._running = False

    def _get_lock(self, profile_id: str) -> asyncio.Lock:
        if profile_id not in self._profile_locks:
            self._profile_locks[profile_id] = asyncio.Lock()
        return self._profile_locks[profile_id]

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self.db.log_event("INFO", "orchestrator", f"Orchestrator started (mode={self.backend.resolve_mode()})")
        await self.proxy.sync_listeners()
        try:
            await self.refresh_usage_and_zombies()
        except Exception as exc:
            self.db.log_event("WARN", "usage", f"Initial usage check warning: {exc}")

        self._bg_tasks = [
            asyncio.create_task(self._heartbeat_and_idle_loop()),
            asyncio.create_task(self._usage_poll_loop()),
        ]

    async def shutdown(self) -> None:
        self._running = False
        for t in self._bg_tasks:
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        await self.proxy.stop_all()
        # Gracefully stop any active sessions so no Colab GPU is left burning credits!
        for pid in list(self._active_sessions.keys()):
            try:
                await self.stop_profile(pid, reason="orchestrator_shutdown")
            except Exception:
                pass

    def get_active_session(self, profile_id: str) -> ActiveSession | None:
        return self._active_sessions.get(profile_id)

    def record_traffic(self, profile_id: str, *, count_request: bool = False) -> None:
        sess = self._active_sessions.get(profile_id)
        if sess:
            sess.last_activity_at = time.time()
            if count_request:
                sess.requests_served += 1

    def adjust_active_connections(self, profile_id: str, delta: int) -> None:
        sess = self._active_sessions.get(profile_id)
        if sess:
            sess.active_connections = max(0, sess.active_connections + delta)
            sess.last_activity_at = time.time()

    def start_profile_in_background(self, profile_id: str, trigger: str = "web_ui") -> None:
        async def _runner() -> None:
            try:
                await self.ensure_profile_ready(profile_id, trigger=trigger)
            except Exception as exc:
                self.db.log_event("ERROR", "lifecycle", f"[{profile_id}] Фоновый запуск не удался: {exc}")

        asyncio.create_task(_runner())

    # --- Budget Guard ---
    def check_budget_allowed(self) -> None:
        settings = self.db.get_settings()
        min_reserve = float(settings.get("min_balance_reserve_cu", 15.0))
        max_daily = float(settings.get("max_daily_burn_cu", 60.0))

        latest = self.db.get_latest_usage()
        if latest and latest.get("balance_cu") is not None:
            bal = float(latest["balance_cu"])
            if bal <= min_reserve:
                raise RuntimeError(
                    f"Блокировка бюджета: остаток {bal:.2f} CU ниже защитного резерва ({min_reserve:.2f} CU)."
                )

        spent_24h = self.db.get_spent_cu_since(time.time() - 86400)
        if spent_24h >= max_daily:
            raise RuntimeError(
                f"Блокировка бюджета: расход за 24ч ({spent_24h:.2f} CU) достиг суточного лимита ({max_daily:.2f} CU)."
            )

    # --- Provisioning & Lifecycle ---
    async def ensure_profile_ready(self, profile_id: str, trigger: str = "manual") -> ActiveSession:
        profile = self.db.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile '{profile_id}' not found")

        existing = self._active_sessions.get(profile_id)
        if existing and existing.status == "READY":
            existing.last_activity_at = time.time()
            return existing

        lock = self._get_lock(profile_id)
        async with lock:
            existing = self._active_sessions.get(profile_id)
            if existing and existing.status == "READY":
                existing.last_activity_at = time.time()
                return existing

            self.check_budget_allowed()
            settings = self.db.get_settings()
            mode = self.backend.resolve_mode()

            if mode == "live" and not (settings.get("public_ssh_host") or "").strip():
                raise RuntimeError(
                    "В режиме LIVE необходимо указать Public IP / DDNS вашего роутера (public_ssh_host) во вкладке «SSH и PAT»."
                )

            latest_usage = self.db.get_latest_usage()
            bal_start = float(latest_usage["balance_cu"]) if (latest_usage and latest_usage.get("balance_cu") is not None) else None

            gpu_chain: list[str] = profile.get("gpu_chain") or ["T4"]
            last_exc: Exception | None = None

            for gpu_candidate in gpu_chain:
                session_id = uuid.uuid4().hex[:12]
                short_prof = "".join(ch for ch in profile_id if ch.isalnum())[:10]
                colab_name = f"orch-{short_prof}-{session_id[:6]}"
                svc_port = allocate_free_loopback_port()
                ctrl_port = allocate_free_loopback_port()
                ctrl_secret = secrets.token_hex(16)

                active = ActiveSession(
                    session_id=session_id,
                    profile_id=profile_id,
                    colab_session_name=colab_name,
                    gpu_type=gpu_candidate,
                    high_mem=bool(profile.get("high_mem", False)),
                    status="PROVISIONING",
                    started_at=time.time(),
                    last_activity_at=time.time(),
                    internal_service_tunnel_port=svc_port,
                    internal_control_tunnel_port=ctrl_port,
                    control_secret=ctrl_secret,
                    mode=mode,
                    balance_start_cu=bal_start,
                )
                self._active_sessions[profile_id] = active
                self.db.record_session_start(
                    session_id=session_id,
                    profile_id=profile_id,
                    colab_session_name=colab_name,
                    gpu_type=gpu_candidate,
                    high_mem=active.high_mem,
                    status="PROVISIONING",
                    balance_start_cu=bal_start,
                    mode=mode,
                )
                self.db.log_event(
                    "INFO",
                    "lifecycle",
                    f"[{profile_id}] Запуск Colab GPU ({gpu_candidate}, mode={mode}, trigger={trigger}) -> сессия {colab_name}",
                )

                agent_script = build_remote_agent_script(
                    profile=profile,
                    settings=settings,
                    private_key_pem=self.ssh_keys.get_private_key_pem(),
                    internal_service_tunnel_port=svc_port,
                    internal_control_tunnel_port=ctrl_port,
                    control_secret=ctrl_secret,
                )

                try:
                    await self.backend.provision_and_bootstrap(
                        session_name=colab_name,
                        gpu_type=gpu_candidate,
                        high_mem=active.high_mem,
                        agent_script_content=agent_script,
                        internal_service_tunnel_port=svc_port,
                        internal_control_tunnel_port=ctrl_port,
                        control_secret=ctrl_secret,
                        profile_id=profile_id,
                    )
                    active.status = "TUNNEL_WAIT"
                    self.db.update_session_record(session_id, status="TUNNEL_WAIT")

                    cold_timeout = float(settings.get("cold_start_timeout_sec", 240))
                    await self._wait_for_tunnel_and_service(active, profile, timeout=cold_timeout)

                    active.status = "READY"
                    active.ready_at = time.time()
                    active.last_activity_at = time.time()
                    self.db.update_session_record(session_id, status="READY", ready_at=active.ready_at)
                    self.db.log_event(
                        "INFO",
                        "lifecycle",
                        f"[{profile_id}] GPU {gpu_candidate} и SSH-туннель ГОТОВЫ за {active.ready_at - active.started_at:.1f}с (порт шлюза :{profile['local_proxy_port']})",
                    )
                    return active

                except Exception as exc:
                    last_exc = exc
                    self.db.log_event(
                        "WARN",
                        "lifecycle",
                        f"[{profile_id}] Не удалось поднять {gpu_candidate} ({exc}). Очистка и проверка fallback...",
                    )
                    try:
                        await self.backend.stop_session(colab_name)
                    except Exception:
                        pass
                    self.db.update_session_record(
                        session_id,
                        status="FAILED",
                        stopped_at=time.time(),
                        stop_reason=str(exc)[:250],
                    )
                    self._active_sessions.pop(profile_id, None)

            raise RuntimeError(f"Все GPU из цепочки {gpu_chain} недоступны. Последняя ошибка: {last_exc}")

    async def _wait_for_tunnel_and_service(
        self,
        session: ActiveSession,
        profile: dict[str, Any],
        timeout: float,
    ) -> None:
        deadline = time.time() + timeout
        ctrl_url = f"http://127.0.0.1:{session.internal_control_tunnel_port}/heartbeat"
        headers = {"X-Control-Secret": session.control_secret}

        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            while time.time() < deadline:
                ctrl_ok = False
                try:
                    resp = await client.get(ctrl_url, headers=headers)
                    if resp.status_code == 200:
                        data = resp.json()
                        session.gpu_telemetry = data.get("gpu", {})
                        session.cache_root = data.get("cache_root", "")
                        session.gdrive_mounted = bool(data.get("gdrive_mounted", False))
                        session.models_status = data.get("models_status", session.models_status)
                        if data.get("bootstrap_status") == "failed":
                            err_detail = data.get("bootstrap_error") or "bootstrap_script exited with error"
                            raise RuntimeError(f"Ошибка bootstrap_script в Colab: {err_detail}")
                        ctrl_ok = True
                except RuntimeError:
                    raise
                except Exception:
                    pass

                if ctrl_ok:
                    # Verify service port inside Colab is accepting connections over reverse tunnel
                    try:
                        reader, writer = await asyncio.wait_for(
                            asyncio.open_connection("127.0.0.1", session.internal_service_tunnel_port),
                            timeout=2.0,
                        )
                        writer.close()
                        await writer.wait_closed()
                        return
                    except Exception:
                        pass

                await asyncio.sleep(1.0 if session.mode == "live" else 0.15)

        raise TimeoutError(f"SSH-туннель или сервис не ответил за {timeout} сек")

    async def stop_profile(self, profile_id: str, reason: str = "manual") -> dict[str, Any]:
        lock = self._get_lock(profile_id)
        async with lock:
            session = self._active_sessions.get(profile_id)
            if not session:
                return {"stopped": False, "reason": "not_running"}

            session.status = "SAVING_CACHE"
            self.db.log_event("INFO", "lifecycle", f"[{profile_id}] Сохранение кэша и остановка сессии ({reason})...")

            # 1. Trigger remote pre-stop hook & Google Drive snapshot over reverse tunnel
            ctrl_url = f"http://127.0.0.1:{session.internal_control_tunnel_port}/prepare-stop"
            try:
                async with httpx.AsyncClient(timeout=45.0, trust_env=False) as client:
                    await client.post(ctrl_url, headers={"X-Control-Secret": session.control_secret})
            except Exception as exc:
                self.db.log_event("WARN", "cache", f"[{profile_id}] Pre-stop hook skipped/failed: {exc}")

            # 2. Terminate Colab VM immediately (`colab stop -s <name>`)
            session.status = "STOPPING"
            try:
                await self.backend.stop_session(session.colab_session_name)
            finally:
                self._active_sessions.pop(profile_id, None)

            # 3. Refresh usage & compute exact / estimated Compute Units spent
            stopped_at = time.time()
            duration_hr = max(0.0, (stopped_at - session.started_at) / 3600.0)
            est_spent = round(duration_hr * DEFAULT_GPU_BURN_RATES.get(session.gpu_type, 2.0), 4)
            bal_end: float | None = None

            try:
                usage = await self.refresh_usage_and_zombies()
                bal_end = usage.get("balance_cu")
                if (
                    bal_end is not None
                    and session.balance_start_cu is not None
                    and session.balance_start_cu >= bal_end
                    and len(self._active_sessions) == 0
                ):
                    actual_delta = round(session.balance_start_cu - bal_end, 4)
                    if actual_delta > 0:
                        est_spent = actual_delta
            except Exception:
                pass

            self.db.update_session_record(
                session.session_id,
                status="STOPPED",
                stopped_at=stopped_at,
                stop_reason=reason,
                balance_end_cu=bal_end,
                estimated_spent_cu=est_spent,
                requests_served=session.requests_served,
            )
            self.db.log_event(
                "INFO",
                "lifecycle",
                f"[{profile_id}] Сессия {session.colab_session_name} погашена ({reason}). Израсходовано ~{est_spent:.3f} CU.",
            )
            return {
                "stopped": True,
                "session_id": session.session_id,
                "colab_session_name": session.colab_session_name,
                "spent_cu": est_spent,
                "reason": reason,
            }

    # --- Google Drive Models Download / Live Sync ---
    async def download_gdrive_models(
        self,
        profile_id: str,
        models: list[dict[str, Any]] | None = None,
        auto_wake: bool = False,
    ) -> dict[str, Any]:
        profile = self.db.get_profile(profile_id)
        if not profile:
            raise ValueError(f"Profile '{profile_id}' not found")

        sess = self._active_sessions.get(profile_id)
        if not sess or sess.status != "READY":
            if not auto_wake:
                raise RuntimeError(
                    f"GPU-сессия '{profile_id}' сейчас не запущена. Запустите GPU или передайте auto_wake=true."
                )
            sess = await self.ensure_profile_ready(profile_id, trigger="gdrive_model_sync")

        items = profile.get("gdrive_models", []) if models is None else models
        if not items:
            return {"ok": True, "results": [], "message": "Список моделей Google Drive пуст"}

        self.db.log_event("INFO", "gdrive", f"[{profile_id}] Скачивание {len(items)} модел(ей) с Google Drive...")
        self.adjust_active_connections(profile_id, +1)
        try:
            async with httpx.AsyncClient(timeout=1800.0, trust_env=False) as client:
                resp = await client.post(
                    f"http://127.0.0.1:{sess.internal_control_tunnel_port}/download-gdrive",
                    headers={"X-Control-Secret": sess.control_secret},
                    json={"models": items},
                )
                data = resp.json()
                for r in data.get("results", []):
                    if r.get("name"):
                        sess.models_status[r["name"]] = r
                status_word = "успешно завершено" if data.get("ok") else "завершено с ошибками"
                self.db.log_event("INFO", "gdrive", f"[{profile_id}] Скачивание с Google Drive {status_word}")
                return data
        finally:
            self.adjust_active_connections(profile_id, -1)

    # --- Ephemeral / Warm Batch Jobs ---
    async def run_job(self, gpu_type: str, script_code: str, profile_id: str | None = None) -> dict[str, Any]:
        self.check_budget_allowed()
        job_id = uuid.uuid4().hex[:12]
        self.db.create_job(job_id, profile_id, gpu_type, script_code)
        self.db.update_job(job_id, status="RUNNING", started_at=time.time())
        self.db.log_event("INFO", "jobs", f"Запуск GPU-задачи {job_id} на {gpu_type}...")

        t0 = time.time()
        try:
            # If python-compute session is already READY, execute instantly over warm tunnel!
            warm = self._active_sessions.get("python-compute")
            if warm and warm.status == "READY" and (profile_id in (None, "python-compute")):
                self.record_traffic("python-compute", count_request=True)
                async with httpx.AsyncClient(timeout=900.0, trust_env=False) as client:
                    resp = await client.post(
                        f"http://127.0.0.1:{warm.internal_service_tunnel_port}/",
                        json={"code": script_code},
                    )
                    if resp.headers.get("content-type", "").startswith("application/json"):
                        data = resp.json()
                        rc = int(data.get("returncode", 0 if resp.status_code == 200 else 1))
                        out = str(data.get("stdout", json.dumps(data) if "stdout" not in data else ""))
                        err = str(data.get("stderr", ""))
                    else:
                        rc, out, err = (0 if resp.status_code == 200 else 1), resp.text, ""
            else:
                rc, out, err = await self.backend.run_ephemeral_job(gpu_type, script_code)

            elapsed_hr = max(0.0, (time.time() - t0) / 3600.0)
            spent = round(elapsed_hr * DEFAULT_GPU_BURN_RATES.get(gpu_type, 2.0), 4)
            status = "SUCCEEDED" if rc == 0 else "FAILED"
            self.db.update_job(
                job_id,
                status=status,
                finished_at=time.time(),
                returncode=rc,
                stdout=out,
                stderr=err,
                estimated_spent_cu=spent,
            )
            await self.refresh_usage_and_zombies()
            self.db.log_event("INFO", "jobs", f"Задача {job_id} завершена ({status}, ~{spent:.4f} CU)")
        except Exception as exc:
            self.db.update_job(
                job_id,
                status="FAILED",
                finished_at=time.time(),
                returncode=-1,
                stderr=str(exc),
            )
            self.db.log_event("ERROR", "jobs", f"Ошибка задачи {job_id}: {exc}")

        return self.db.get_job(job_id) or {}

    # --- Usage & Zombie Monitoring ---
    async def refresh_usage_and_zombies(self) -> dict[str, Any]:
        usage = await self.backend.get_usage()
        snap = self.db.add_usage_snapshot(
            balance_cu=usage.balance_cu,
            burn_rate_cu_per_hr=usage.burn_rate_cu_per_hr,
            tier_name=usage.tier_name,
            raw_output=usage.raw_output,
            source=usage.source,
        )

        remote_list = await self.backend.list_remote_sessions()
        known_names = {s.colab_session_name for s in self._active_sessions.values()}
        zombies = [r for r in remote_list if r.name not in known_names]
        self._zombies = zombies

        settings = self.db.get_settings()
        if zombies and settings.get("auto_kill_zombies"):
            for z in list(zombies):
                try:
                    await self.backend.stop_session(z.name)
                    self.db.log_event("WARN", "zombie_guard", f"Автоматически погашена неучтённая сессия Colab: {z.name}")
                    self._zombies.remove(z)
                except Exception as exc:
                    self.db.log_event("ERROR", "zombie_guard", f"Не удалось погасить зомби-сессию {z.name}: {exc}")

        # Emergency reserve check for active sessions
        min_res = float(settings.get("min_balance_reserve_cu", 15.0))
        if usage.balance_cu is not None and usage.balance_cu <= min_res and self._active_sessions:
            self.db.log_event(
                "WARN",
                "budget_guard",
                f"Остаток {usage.balance_cu:.2f} CU достиг резерва ({min_res:.2f} CU)! Аварийное гашение активных GPU...",
            )
            for pid in list(self._active_sessions.keys()):
                asyncio.create_task(self.stop_profile(pid, reason="low_balance_circuit_breaker"))

        return snap

    async def kill_zombie_session(self, session_name: str) -> None:
        await self.backend.stop_session(session_name)
        self._zombies = [z for z in self._zombies if z.name != session_name]
        self.db.log_event("INFO", "zombie_guard", f"Вручную погашена сторонняя Colab-сессия: {session_name}")
        await self.refresh_usage_and_zombies()

    # --- Background Watchdogs ---
    async def _heartbeat_and_idle_loop(self) -> None:
        while self._running:
            await asyncio.sleep(10.0)
            for pid, sess in list(self._active_sessions.items()):
                if sess.status != "READY":
                    continue
                profile = self.db.get_profile(pid)
                if not profile:
                    continue

                now = time.time()
                idle_ttl = int(profile.get("idle_ttl_sec", 300))
                max_rt = int(profile.get("max_runtime_sec", 7200))

                if sess.active_connections > 0:
                    sess.last_activity_at = now
                elif idle_ttl > 0 and (now - sess.last_activity_at) >= idle_ttl:
                    asyncio.create_task(self.stop_profile(pid, reason=f"idle_timeout_{idle_ttl}s"))
                    continue

                if max_rt > 0 and (now - sess.started_at) >= max_rt:
                    asyncio.create_task(self.stop_profile(pid, reason=f"max_runtime_{max_rt}s"))
                    continue

                # Send heartbeat to keep Colab Dead Man's Switch alive & pull GPU metrics
                try:
                    async with httpx.AsyncClient(timeout=4.0, trust_env=False) as client:
                        resp = await client.get(
                            f"http://127.0.0.1:{sess.internal_control_tunnel_port}/heartbeat",
                            headers={"X-Control-Secret": sess.control_secret},
                        )
                        if resp.status_code == 200:
                            payload = resp.json()
                            sess.gpu_telemetry = payload.get("gpu", {})
                            sess.cache_root = payload.get("cache_root", sess.cache_root)
                            sess.gdrive_mounted = bool(payload.get("gdrive_mounted", sess.gdrive_mounted))
                            sess.models_status = payload.get("models_status", sess.models_status)
                except Exception as exc:
                    sess.last_error = f"Heartbeat warning: {exc}"

    async def _usage_poll_loop(self) -> None:
        while self._running:
            interval = max(30, int(self.db.get_settings().get("usage_poll_interval_sec", 120)))
            await asyncio.sleep(interval)
            try:
                await self.refresh_usage_and_zombies()
            except Exception as exc:
                self.db.log_event("WARN", "usage", f"Ошибка фонового опроса баланса: {exc}")

    # --- Aggregated State for Dashboard & API ---
    def get_dashboard_state(self) -> dict[str, Any]:
        settings = self.db.get_settings()
        profiles = self.db.list_profiles()
        proxy_map = self.proxy.get_proxy_status()

        enriched_profiles = []
        for p in profiles:
            pid = p["id"]
            sess = self._active_sessions.get(pid)
            enriched_profiles.append(
                {
                    **p,
                    "proxy_state": proxy_map.get(pid, {"listening": False, "port": None, "error": None}),
                    "active_session": sess.to_dict(p["idle_ttl_sec"], p["max_runtime_sec"]) if sess else None,
                }
            )

        now = time.time()
        return {
            "mode": self.backend.resolve_mode(),
            "cli_installed": self.backend.is_cli_installed(),
            "settings": settings,
            "usage": {
                "latest": self.db.get_latest_usage(),
                "spent_24h_cu": self.db.get_spent_cu_since(now - 86400),
                "spent_30d_cu": self.db.get_spent_cu_since(now - 86400 * 30),
                "active_sessions_count": len(self._active_sessions),
            },
            "zombies": [
                {"name": z.name, "gpu_type": z.gpu_type, "status": z.status, "raw_line": z.raw_line}
                for z in self._zombies
            ],
            "profiles": enriched_profiles,
            "recent_sessions": self.db.list_session_history(limit=20),
            "recent_jobs": self.db.list_jobs(limit=15),
            "events": self.db.list_events(limit=60),
        }
