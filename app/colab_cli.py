from __future__ import annotations

import asyncio
import json
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import DEFAULT_GPU_BURN_RATES


@dataclass
class UsageInfo:
    balance_cu: float | None
    burn_rate_cu_per_hr: float | None
    tier_name: str
    raw_output: str
    source: str = "cli"


@dataclass
class RemoteSessionInfo:
    name: str
    gpu_type: str = "UNKNOWN"
    status: str = "RUNNING"
    raw_line: str = ""


def parse_colab_usage_output(raw: str) -> UsageInfo:
    """
    Parses output of `colab usage` (supports JSON if emitted, or human-readable CLI output).
    Extracts remaining Compute Units, active burn rate (CU/hr), and plan tier (Pro / Pro+ / Ultra).
    """
    text = (raw or "").strip()
    if not text:
        return UsageInfo(balance_cu=None, burn_rate_cu_per_hr=None, tier_name="Unknown", raw_output="")

    # Try JSON first
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            bal = next(
                (obj[k] for k in ("balance", "compute_units", "remaining_units") if obj.get(k) is not None),
                None,
            )
            rate = next(
                (obj[k] for k in ("burn_rate", "usage_rate", "rate_per_hour") if obj.get(k) is not None),
                0.0,
            )
            tier = obj.get("tier") or obj.get("subscription") or "Colab Paid"
            return UsageInfo(
                balance_cu=float(bal) if bal is not None else None,
                burn_rate_cu_per_hr=float(rate) if rate is not None else 0.0,
                tier_name=str(tier),
                raw_output=text,
            )
        except Exception:
            pass

    tier = "Colab Paid"
    for candidate in ("Ultra", "Pro+", "Pro", "Pay As You Go", "Free"):
        if re.search(rf"\b{re.escape(candidate)}\b", text, re.IGNORECASE):
            tier = f"Google AI / Colab {candidate}"
            break

    # Match balance patterns like:
    # "Compute units: 184.52" | "Balance: 2940.5 CU" | "192.4 compute units remaining" | "Available: 150.00"
    balance_cu: float | None = None
    bal_patterns = [
        r"(?:balance|available|remaining|compute\s*units(?:\s*balance)?)[^\d\n]{0,25}(\d+(?:[.,]\d+)?)",
        r"(\d+(?:[.,]\d+)?)\s*(?:compute\s*units|CU)\s*(?:remaining|available|left)?",
    ]
    for pat in bal_patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            balance_cu = float(m.group(1).replace(",", "."))
            break

    # Match burn rate patterns like: "Burn rate: 4.82 / hr" | "Usage rate: 1.96 CU/h" | "4.8 units/hour"
    burn_rate: float | None = 0.0
    rate_patterns = [
        r"(?:rate|burn|consuming)[^\d\n]{0,25}(\d+(?:[.,]\d+)?)\s*(?:CU|units?)?\s*(?:/|per\s*)\s*h(?:our|r)?",
        r"(\d+(?:[.,]\d+)?)\s*(?:CU|compute\s*units?)\s*(?:/|per\s*)\s*h(?:our|r)?",
    ]
    for pat in rate_patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            burn_rate = float(m.group(1).replace(",", "."))
            break

    return UsageInfo(
        balance_cu=balance_cu,
        burn_rate_cu_per_hr=burn_rate,
        tier_name=tier,
        raw_output=text,
    )


def parse_colab_sessions_output(raw: str) -> list[RemoteSessionInfo]:
    """Parses output of `colab sessions` into structured active sessions."""
    text = (raw or "").strip()
    if not text:
        return []

    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
            items = data if isinstance(data, list) else data.get("sessions", [])
            return [
                RemoteSessionInfo(
                    name=str(item.get("name") or item.get("id") or "unnamed"),
                    gpu_type=str(item.get("accelerator") or item.get("gpu") or "CPU"),
                    status=str(item.get("status") or "RUNNING"),
                    raw_line=json.dumps(item),
                )
                for item in items
            ]
        except Exception:
            pass

    results: list[RemoteSessionInfo] = []
    ignore_headers = {"name", "session", "id", "no", "none", "---"}
    for line in text.splitlines():
        clean = line.strip()
        if not clean or "no active" in clean.lower() or clean.startswith("─") or clean.startswith("-"):
            continue
        tokens = clean.split()
        first = tokens[0].strip("│|:")
        if not first or first.lower() in ignore_headers:
            continue
        gpu = "CPU"
        for g in ("H100", "A100", "L4", "G4", "T4"):
            if re.search(rf"\b{g}\b", clean, re.IGNORECASE):
                gpu = g
                break
        results.append(RemoteSessionInfo(name=first, gpu_type=gpu, status="RUNNING", raw_line=clean))
    return results


@dataclass
class MockRuntimeHandle:
    session_name: str
    gpu_type: str
    high_mem: bool
    started_at: float
    service_server: asyncio.AbstractServer | None = None
    control_server: asyncio.AbstractServer | None = None
    profile_id: str = ""


class ColabBackend:
    """
    Unified interface for Google Colab runtime orchestration:
    - `live`: executes official `google-colab-cli` (`colab new`, `colab upload`, `colab exec`, `colab stop`, `colab usage`, `colab sessions`)
    - `mock`: realistic local simulator for Windows / dry-run testing without consuming Compute Units
    """

    def __init__(self, get_settings_fn: Any) -> None:
        self._get_settings = get_settings_fn
        self._mock_sessions: dict[str, MockRuntimeHandle] = {}
        self._mock_balance_cu: float = 200.0
        self._mock_last_tick: float = time.time()

    def resolve_mode(self) -> str:
        settings = self._get_settings()
        configured = settings.get("execution_mode", "auto")
        if configured in ("live", "mock"):
            return configured
        cli_bin = settings.get("colab_cli_bin", "colab")
        if sys.platform != "win32" and shutil.which(cli_bin):
            return "live"
        return "mock"

    def is_cli_installed(self) -> bool:
        cli_bin = self._get_settings().get("colab_cli_bin", "colab")
        return shutil.which(cli_bin) is not None

    def set_mock_balance(self, balance_cu: float) -> None:
        self._tick_mock_billing()
        self._mock_balance_cu = max(0.0, float(balance_cu))

    def _tick_mock_billing(self) -> None:
        now = time.time()
        elapsed_hr = max(0.0, (now - self._mock_last_tick) / 3600.0)
        self._mock_last_tick = now
        burn = sum(DEFAULT_GPU_BURN_RATES.get(s.gpu_type, 2.0) for s in self._mock_sessions.values())
        self._mock_balance_cu = max(0.0, self._mock_balance_cu - burn * elapsed_hr)

    async def _run_cli(self, args: list[str], timeout: float = 180.0) -> tuple[int, str, str]:
        cli_bin = self._get_settings().get("colab_cli_bin", "colab")
        proc = await asyncio.create_subprocess_exec(
            cli_bin,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise TimeoutError(f"Command `{cli_bin} {' '.join(args)}` timed out after {timeout}s")
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def get_usage(self) -> UsageInfo:
        if self.resolve_mode() == "mock":
            self._tick_mock_billing()
            rate = sum(DEFAULT_GPU_BURN_RATES.get(s.gpu_type, 2.0) for s in self._mock_sessions.values())
            raw = (
                "[SIMULATION] Plan: Google AI Pro (Simulated)\n"
                f"Compute units remaining: {self._mock_balance_cu:.2f} CU\n"
                f"Current burn rate: {rate:.2f} CU/hr ({len(self._mock_sessions)} active sessions)"
            )
            return UsageInfo(
                balance_cu=round(self._mock_balance_cu, 2),
                burn_rate_cu_per_hr=round(rate, 2),
                tier_name="Google AI Pro (Simulation)",
                raw_output=raw,
                source="mock",
            )

        rc, out, err = await self._run_cli(["usage"], timeout=30.0)
        combined = (out + "\n" + err).strip()
        if rc != 0:
            raise RuntimeError(f"`colab usage` failed (code {rc}): {combined}")
        info = parse_colab_usage_output(combined)
        info.source = "cli"
        return info

    async def list_remote_sessions(self) -> list[RemoteSessionInfo]:
        if self.resolve_mode() == "mock":
            self._tick_mock_billing()
            return [
                RemoteSessionInfo(
                    name=s.session_name,
                    gpu_type=s.gpu_type,
                    status="RUNNING",
                    raw_line=f"{s.session_name}  {s.gpu_type}  RUNNING (mock)",
                )
                for s in self._mock_sessions.values()
            ]

        rc, out, err = await self._run_cli(["sessions"], timeout=30.0)
        if rc != 0:
            raise RuntimeError(f"`colab sessions` failed (code {rc}): {(out + err).strip()}")
        return parse_colab_sessions_output(out)

    async def provision_and_bootstrap(
        self,
        *,
        session_name: str,
        gpu_type: str,
        high_mem: bool,
        agent_script_content: str,
        internal_service_tunnel_port: int,
        internal_control_tunnel_port: int,
        control_secret: str,
        profile_id: str,
    ) -> None:
        if self.resolve_mode() == "mock":
            await self._start_mock_runtime(
                session_name=session_name,
                gpu_type=gpu_type,
                high_mem=high_mem,
                internal_service_tunnel_port=internal_service_tunnel_port,
                internal_control_tunnel_port=internal_control_tunnel_port,
                control_secret=control_secret,
                profile_id=profile_id,
            )
            return

        # 1. Allocate Colab GPU VM via `colab new`
        cmd = ["new", "-s", session_name, "--gpu", gpu_type]
        if high_mem:
            cmd.append("--high-mem")
        rc, out, err = await self._run_cli(cmd, timeout=180.0)
        if rc != 0:
            raise RuntimeError(f"Failed to allocate GPU {gpu_type}: {(out + ' ' + err).strip()}")

        # 2. Upload remote_agent.py and launch it in background inside the Colab runtime
        with tempfile.TemporaryDirectory() as tmp_dir:
            agent_file = Path(tmp_dir) / "remote_agent.py"
            launcher_file = Path(tmp_dir) / "launch_agent.py"

            agent_file.write_text(agent_script_content, encoding="utf-8")
            launcher_file.write_text(
                "import subprocess, sys, time\n"
                "with open('/content/remote_agent.log', 'w') as lf:\n"
                "    proc = subprocess.Popen(\n"
                "        [sys.executable, '/content/remote_agent.py'],\n"
                "        stdin=subprocess.DEVNULL,\n"
                "        stdout=lf,\n"
                "        stderr=subprocess.STDOUT,\n"
                "        close_fds=True,\n"
                "        start_new_session=True,\n"
                "    )\n"
                "time.sleep(1.5)\n"
                "print('AGENT_PID', proc.pid)\n",
                encoding="utf-8",
            )

            rc_up, out_up, err_up = await self._run_cli(
                ["upload", "-s", session_name, str(agent_file), "/content/remote_agent.py"],
                timeout=60.0,
            )
            if rc_up != 0:
                await self.stop_session(session_name)
                raise RuntimeError(f"`colab upload` failed: {(out_up + ' ' + err_up).strip()}")

            rc_ex, out_ex, err_ex = await self._run_cli(
                ["exec", "-s", session_name, "-f", str(launcher_file)],
                timeout=120.0,
            )
            if rc_ex != 0:
                await self.stop_session(session_name)
                raise RuntimeError(f"`colab exec` bootstrap failed: {(out_ex + ' ' + err_ex).strip()}")

    async def stop_session(self, session_name: str) -> None:
        if self.resolve_mode() == "mock":
            self._tick_mock_billing()
            handle = self._mock_sessions.pop(session_name, None)
            if handle:
                for srv in (handle.service_server, handle.control_server):
                    if srv:
                        srv.close()
                        await srv.wait_closed()
            return

        rc, out, err = await self._run_cli(["stop", "-s", session_name], timeout=60.0)
        if rc != 0 and "not found" not in (out + err).lower():
            raise RuntimeError(f"`colab stop -s {session_name}` failed: {(out + ' ' + err).strip()}")

    async def run_ephemeral_job(self, gpu_type: str, script_code: str, timeout: float = 900.0) -> tuple[int, str, str]:
        """Runs a standalone script via `colab run --gpu <GPU>` (auto-provisions and auto-stops)."""
        if self.resolve_mode() == "mock":
            self._tick_mock_billing()
            await asyncio.sleep(0.4)
            # Deduct small mock cost (~30 seconds of GPU)
            self._mock_balance_cu = max(
                0.0, self._mock_balance_cu - DEFAULT_GPU_BURN_RATES.get(gpu_type, 2.0) * (30.0 / 3600.0)
            )
            simulated_out = (
                f"[SIMULATION colab run --gpu {gpu_type}]\n"
                f"CUDA device: NVIDIA {gpu_type} (Simulated)\n"
                f"Executed {len(script_code.splitlines())} lines of Python code successfully.\n"
            )
            return 0, simulated_out, ""

        with tempfile.TemporaryDirectory() as tmp_dir:
            script_path = Path(tmp_dir) / "job_script.py"
            script_path.write_text(script_code, encoding="utf-8")
            return await self._run_cli(["run", "--gpu", gpu_type, str(script_path)], timeout=timeout)

    async def _start_mock_runtime(
        self,
        *,
        session_name: str,
        gpu_type: str,
        high_mem: bool,
        internal_service_tunnel_port: int,
        internal_control_tunnel_port: int,
        control_secret: str,
        profile_id: str,
    ) -> None:
        """Spins up lightweight local TCP/HTTP mock endpoints mimicking the Reverse SSH tunneled Colab GPU VM."""
        self._tick_mock_billing()
        await asyncio.sleep(0.35)
        started_at = time.time()

        async def handle_service(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                req_bytes = await asyncio.wait_for(reader.read(65536), timeout=5.0)
                first_line = req_bytes.decode("utf-8", errors="replace").splitlines()[0] if req_bytes else "GET /"
                parts = first_line.split()
                method = parts[0] if parts else "GET"
                path = parts[1] if len(parts) > 1 else "/"

                if profile_id == "ollama-llm" and path.startswith("/api/tags"):
                    payload = {"models": [{"name": "qwen2.5:14b", "size": 9000000000, "device": f"Colab {gpu_type}"}]}
                else:
                    payload = {
                        "status": "ok",
                        "simulated": True,
                        "profile_id": profile_id,
                        "colab_session": session_name,
                        "gpu": f"NVIDIA {gpu_type}",
                        "method": method,
                        "path": path,
                    }
                body = json.dumps(payload).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                writer.write(resp)
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()

        mock_models_status: dict[str, Any] = {}

        async def handle_control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                req_bytes = await asyncio.wait_for(reader.read(65536), timeout=5.0)
                text = req_bytes.decode("utf-8", errors="replace")
                if control_secret and f"X-Control-Secret: {control_secret}".lower() not in text.lower():
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return

                first_line = text.splitlines()[0] if text else "GET /heartbeat"
                if "/prepare-stop" in first_line:
                    payload = {
                        "saved": True,
                        "cache_root": f"/content/drive/MyDrive/colab-gpu-cache/{profile_id}",
                        "duration_sec": 0.12,
                    }
                elif "/download-gdrive" in first_line:
                    body_str = text.split("\r\n\r\n", 1)[1] if "\r\n\r\n" in text else "{}"
                    req_obj = json.loads(body_str or "{}")
                    items = req_obj.get("models") if isinstance(req_obj.get("models"), list) else ([req_obj] if req_obj.get("source") else [])
                    results = []
                    for it in items:
                        m_name = str(it.get("name") or it.get("source") or "model")
                        target = str(it.get("target_path") or f"models/{m_name}")
                        res_item = {
                            "name": m_name,
                            "status": "ready",
                            "source_type": it.get("source_type", "auto"),
                            "target": f"/content/.colab_cache/{profile_id}/{target}",
                            "skipped": False,
                            "size_mb": 4200.0,
                            "duration_sec": 0.15,
                        }
                        mock_models_status[m_name] = res_item
                        results.append(res_item)
                    payload = {"ok": True, "results": results}
                else:
                    vram_map = {"T4": 15360.0, "L4": 23034.0, "A100": 40960.0, "H100": 81920.0}
                    total_mb = vram_map.get(gpu_type, 15360.0)
                    payload = {
                        "ok": True,
                        "profile_id": profile_id,
                        "uptime_sec": round(time.time() - started_at, 1),
                        "cache_root": f"/content/drive/MyDrive/colab-gpu-cache/{profile_id}",
                        "gdrive_mounted": False,
                        "bootstrap_status": "ready",
                        "bootstrap_error": "",
                        "models_status": mock_models_status,
                        "gpu": {
                            "gpu_name": f"NVIDIA {gpu_type} (Simulated)",
                            "gpu_util_pct": 18.5,
                            "vram_used_mb": round(total_mb * 0.34, 1),
                            "vram_total_mb": total_mb,
                            "temp_c": 52.0,
                        },
                    }
                body = json.dumps(payload).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                writer.write(resp)
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()

        srv_service = await asyncio.start_server(handle_service, "127.0.0.1", internal_service_tunnel_port)
        srv_control = await asyncio.start_server(handle_control, "127.0.0.1", internal_control_tunnel_port)

        self._mock_sessions[session_name] = MockRuntimeHandle(
            session_name=session_name,
            gpu_type=gpu_type,
            high_mem=high_mem,
            started_at=started_at,
            service_server=srv_service,
            control_server=srv_control,
            profile_id=profile_id,
        )
