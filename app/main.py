from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import BASE_DIR
from app.orchestrator import GPUOrchestrator

STATIC_DIR = BASE_DIR / "static"


class GDriveModelItem(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    source: str = Field(..., min_length=2, max_length=1000)
    source_type: str = Field(default="auto", pattern=r"^(auto|file|folder|rclone|mydrive)$")
    target_path: str = Field(default="", max_length=300)
    extract: bool = False
    enabled: bool = True
    force: bool = False


class GDriveSyncPayload(BaseModel):
    models: list[GDriveModelItem] | None = None
    auto_wake: bool = False


class GDriveAddModelPayload(GDriveModelItem):
    download_now: bool = False
    auto_wake: bool = False


class ProfilePayload(BaseModel):
    id: str = Field(..., pattern=r"^[a-zA-Z0-9_-]{2,40}$")
    name: str
    category: str = "custom"
    description: str = ""
    gpu_chain: list[str] = Field(default_factory=lambda: ["L4", "T4"])
    high_mem: bool = False
    local_proxy_port: int = Field(default=0, ge=0, le=65535)
    auto_wake_on_traffic: bool = True
    remote_service_port: int = Field(..., ge=1, le=65535)
    healthcheck_path: str = "/"
    idle_ttl_sec: int = Field(default=300, ge=30, le=86400)
    max_runtime_sec: int = Field(default=7200, ge=120, le=86400)
    use_gdrive_cache: bool = True
    cache_subdirs: list[str] = Field(default_factory=list)
    archive_env: bool = False
    bootstrap_script: str = ""
    pre_stop_script: str = ""
    env_vars: dict[str, str] = Field(default_factory=dict)
    gdrive_models: list[GDriveModelItem] = Field(default_factory=list)


class JobSubmitPayload(BaseModel):
    gpu_type: str = "T4"
    profile_id: str | None = "python-compute"
    script_code: str
    wait: bool = True


class MockBalancePayload(BaseModel):
    balance_cu: float = Field(..., ge=0.0, le=50000.0)


class SettingsPatch(BaseModel):
    execution_mode: str | None = Field(default=None, pattern=r"^(auto|live|mock)$")
    colab_cli_bin: str | None = None
    api_token: str | None = None
    public_ssh_host: str | None = None
    public_ssh_port: int | None = Field(default=None, ge=1, le=65535)
    ssh_tunnel_user: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._-]{1,32}$")
    internal_bind_host: str | None = None
    orchestrator_public_callback_port: int | None = Field(default=None, ge=1, le=65535)
    min_balance_reserve_cu: float | None = Field(default=None, ge=0.0, le=50000.0)
    max_daily_burn_cu: float | None = Field(default=None, ge=0.5, le=50000.0)
    usage_poll_interval_sec: int | None = Field(default=None, ge=30, le=3600)
    auto_kill_zombies: bool | None = None
    deadman_timeout_sec: int | None = Field(default=None, ge=60, le=3600)
    cold_start_timeout_sec: int | None = Field(default=None, ge=30, le=1200)
    gdrive_cache_dir: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9._/-]{1,80}$")
    rclone_config: str | None = None


def create_app(orchestrator: GPUOrchestrator | None = None) -> FastAPI:
    orch = orchestrator or GPUOrchestrator()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await orch.start()
        try:
            yield
        finally:
            await orch.shutdown()

    app = FastAPI(
        title="Colab GPU Orchestrator & Local Gateway",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.orchestrator = orch

    async def verify_api_token(
        request: Request,
        x_api_key: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> None:
        configured = (orch.db.get_settings().get("api_token") or "").strip()
        if not configured:
            return
        bearer = ""
        if authorization and authorization.lower().startswith("bearer "):
            bearer = authorization[7:].strip()
        token = x_api_key or bearer or request.query_params.get("api_key", "")
        if token != configured:
            raise HTTPException(status_code=401, detail="Invalid or missing API token")

    # --- Unauthenticated Healthcheck (for Docker HEALTHCHECK / uptime monitors) ---
    @app.get("/api/v1/health")
    async def healthcheck() -> dict[str, Any]:
        return {
            "status": "ok",
            "mode": orch.backend.resolve_mode(),
            "active_sessions": len(orch._active_sessions),
        }

    # --- Dashboard & Overview ---
    @app.get("/api/v1/dashboard", dependencies=[Depends(verify_api_token)])
    async def get_dashboard() -> dict[str, Any]:
        return orch.get_dashboard_state()

    # --- Profiles CRUD ---
    @app.get("/api/v1/profiles", dependencies=[Depends(verify_api_token)])
    async def list_profiles() -> list[dict[str, Any]]:
        return orch.db.list_profiles()

    @app.post("/api/v1/profiles", dependencies=[Depends(verify_api_token)])
    async def create_or_update_profile(payload: ProfilePayload) -> dict[str, Any]:
        saved = orch.db.upsert_profile(payload.model_dump())
        await orch.proxy.sync_listeners()
        orch.db.log_event("INFO", "profiles", f"Профиль '{saved['id']}' сохранён (порт шлюза :{saved['local_proxy_port']})")
        return saved

    @app.delete("/api/v1/profiles/{profile_id}", dependencies=[Depends(verify_api_token)])
    async def delete_profile(profile_id: str) -> dict[str, Any]:
        if orch.get_active_session(profile_id):
            await orch.stop_profile(profile_id, reason="profile_deleted")
        ok = orch.db.delete_profile(profile_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Profile not found")
        await orch.proxy.sync_listeners()
        return {"deleted": True, "id": profile_id}

    # --- GPU Runtime Control (for Web UI & External Local Apps) ---
    @app.post("/api/v1/profiles/{profile_id}/start", dependencies=[Depends(verify_api_token)])
    async def start_profile_async(profile_id: str) -> dict[str, Any]:
        if not orch.db.get_profile(profile_id):
            raise HTTPException(status_code=404, detail="Profile not found")
        try:
            orch.check_budget_allowed()
        except RuntimeError as exc:
            raise HTTPException(status_code=402, detail=str(exc))

        orch.start_profile_in_background(profile_id, trigger="web_ui")
        return {"accepted": True, "profile_id": profile_id}

    @app.post("/api/v1/profiles/{profile_id}/ensure", dependencies=[Depends(verify_api_token)])
    async def ensure_profile_blocking(profile_id: str, request: Request) -> dict[str, Any]:
        """
        Idempotent endpoint for external microservices on your network:
        Wakes up the Colab GPU if needed, waits until Reverse SSH tunnel is READY,
        and returns the local gateway endpoint URL.
        """
        profile = orch.db.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail="Profile not found")
        try:
            sess = await orch.ensure_profile_ready(profile_id, trigger="api_ensure")
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))

        host_hdr = (request.headers.get("host") or "127.0.0.1").split(":")[0]
        port = profile["local_proxy_port"] or sess.internal_service_tunnel_port
        return {
            "ready": True,
            "profile_id": profile_id,
            "gpu_type": sess.gpu_type,
            "endpoint": f"http://{host_hdr}:{port}",
            "session": sess.to_dict(profile["idle_ttl_sec"], profile["max_runtime_sec"]),
        }

    @app.post("/api/v1/profiles/{profile_id}/stop", dependencies=[Depends(verify_api_token)])
    async def stop_profile_endpoint(profile_id: str) -> dict[str, Any]:
        return await orch.stop_profile(profile_id, reason="manual_stop")

    @app.post("/api/v1/profiles/{profile_id}/touch", dependencies=[Depends(verify_api_token)])
    async def touch_profile_endpoint(profile_id: str) -> dict[str, Any]:
        orch.record_traffic(profile_id, count_request=False)
        return {"ok": True}

    # --- Google Drive Models Management & Live Download ---
    @app.post("/api/v1/profiles/{profile_id}/models", dependencies=[Depends(verify_api_token)])
    async def add_profile_gdrive_model(profile_id: str, payload: GDriveAddModelPayload) -> dict[str, Any]:
        profile = orch.db.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail="Profile not found")

        item_dict = payload.model_dump(exclude={"download_now", "auto_wake"})
        models = list(profile.get("gdrive_models") or [])
        models = [m for m in models if m.get("name") != item_dict["name"]]
        models.append(item_dict)
        profile["gdrive_models"] = models
        orch.db.upsert_profile(profile)
        orch.db.log_event("INFO", "gdrive", f"[{profile_id}] Добавлена модель GDrive: {item_dict['name']}")

        download_result = None
        if payload.download_now:
            try:
                download_result = await orch.download_gdrive_models(
                    profile_id, models=[item_dict], auto_wake=payload.auto_wake
                )
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc))

        return {"ok": True, "profile_id": profile_id, "gdrive_models": models, "download_result": download_result}

    @app.delete("/api/v1/profiles/{profile_id}/models/{model_name}", dependencies=[Depends(verify_api_token)])
    async def delete_profile_gdrive_model(profile_id: str, model_name: str) -> dict[str, Any]:
        profile = orch.db.get_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail="Profile not found")
        models = [m for m in (profile.get("gdrive_models") or []) if m.get("name") != model_name]
        profile["gdrive_models"] = models
        orch.db.upsert_profile(profile)
        return {"ok": True, "profile_id": profile_id, "gdrive_models": models}

    @app.post("/api/v1/profiles/{profile_id}/models/sync", dependencies=[Depends(verify_api_token)])
    async def sync_profile_gdrive_models(profile_id: str, payload: GDriveSyncPayload | None = None) -> dict[str, Any]:
        if not orch.db.get_profile(profile_id):
            raise HTTPException(status_code=404, detail="Profile not found")
        req = payload or GDriveSyncPayload()
        custom_models = [m.model_dump() for m in req.models] if req.models is not None else None
        try:
            return await orch.download_gdrive_models(profile_id, models=custom_models, auto_wake=req.auto_wake)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    # --- Jobs API ---
    @app.get("/api/v1/jobs", dependencies=[Depends(verify_api_token)])
    async def list_jobs() -> list[dict[str, Any]]:
        return orch.db.list_jobs(limit=30)

    @app.post("/api/v1/jobs", dependencies=[Depends(verify_api_token)])
    async def submit_job(payload: JobSubmitPayload) -> dict[str, Any]:
        try:
            orch.check_budget_allowed()
        except RuntimeError as exc:
            raise HTTPException(status_code=402, detail=str(exc))

        if payload.wait:
            return await orch.run_job(payload.gpu_type, payload.script_code, payload.profile_id)

        task = asyncio.create_task(orch.run_job(payload.gpu_type, payload.script_code, payload.profile_id))
        await asyncio.sleep(0.05)
        jobs = orch.db.list_jobs(limit=1)
        return jobs[0] if jobs else {"queued": True, "bg": not task.done()}

    @app.get("/api/v1/jobs/{job_id}", dependencies=[Depends(verify_api_token)])
    async def get_job(job_id: str) -> dict[str, Any]:
        job = orch.db.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job

    # --- Compute Units & Zombies ---
    @app.get("/api/v1/usage", dependencies=[Depends(verify_api_token)])
    async def get_usage_summary() -> dict[str, Any]:
        return {
            "latest": orch.db.get_latest_usage(),
            "history": orch.db.list_usage_snapshots(limit=50),
            "sessions": orch.db.list_session_history(limit=40),
        }

    @app.post("/api/v1/usage/refresh", dependencies=[Depends(verify_api_token)])
    async def refresh_usage() -> dict[str, Any]:
        try:
            snap = await orch.refresh_usage_and_zombies()
            return {"ok": True, "snapshot": snap}
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.post("/api/v1/usage/mock-balance", dependencies=[Depends(verify_api_token)])
    async def set_mock_balance(payload: MockBalancePayload) -> dict[str, Any]:
        orch.backend.set_mock_balance(payload.balance_cu)
        snap = await orch.refresh_usage_and_zombies()
        return {"ok": True, "snapshot": snap}

    @app.post("/api/v1/zombies/{session_name}/kill", dependencies=[Depends(verify_api_token)])
    async def kill_zombie(session_name: str) -> dict[str, Any]:
        await orch.kill_zombie_session(session_name)
        return {"killed": True, "session_name": session_name}

    # --- Settings & SSH Setup ---
    @app.get("/api/v1/settings", dependencies=[Depends(verify_api_token)])
    async def get_settings() -> dict[str, Any]:
        return orch.db.get_settings()

    @app.put("/api/v1/settings", dependencies=[Depends(verify_api_token)])
    async def update_settings(patch: SettingsPatch) -> dict[str, Any]:
        clean_patch = patch.model_dump(exclude_none=True)
        updated = orch.db.update_settings(clean_patch)
        orch.db.log_event("INFO", "settings", "Настройки оркестратора обновлены")
        return updated

    @app.get("/api/v1/ssh-info", dependencies=[Depends(verify_api_token)])
    async def get_ssh_info() -> dict[str, str]:
        return orch.ssh_keys.get_public_info()

    @app.post("/api/v1/ssh-info/rotate", dependencies=[Depends(verify_api_token)])
    async def rotate_ssh_keys() -> dict[str, str]:
        info = orch.ssh_keys.rotate_keypair()
        orch.db.log_event("WARN", "ssh", "SSH-ключи туннеля перегенерированы — обновите authorized_keys на сервере!")
        return info

    # --- Static Frontend ---
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def serve_index():
        return FileResponse(str(STATIC_DIR / "index.html"))

    return app


app = create_app()
