from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from app.colab_cli import parse_colab_sessions_output, parse_colab_usage_output
from app.database import Database
from app.main import create_app
from app.orchestrator import GPUOrchestrator, allocate_free_loopback_port
from app.remote_payload import build_remote_agent_script
from app.ssh_manager import SSHKeyManager


def test_parse_colab_usage_variants() -> None:
    text_out = """
    Account Tier: Google AI Ultra
    Compute units remaining: 2845.75 CU
    Current usage rate: 4.82 CU/hr
    """
    info = parse_colab_usage_output(text_out)
    assert info.balance_cu == pytest.approx(2845.75)
    assert info.burn_rate_cu_per_hr == pytest.approx(4.82)
    assert "Ultra" in info.tier_name

    json_out = '{"balance": 192.4, "burn_rate": 1.96, "tier": "Pro"}'
    info2 = parse_colab_usage_output(json_out)
    assert info2.balance_cu == pytest.approx(192.4)
    assert info2.burn_rate_cu_per_hr == pytest.approx(1.96)

    # Regression: 0.0 balance must NOT be coerced to None
    zero_out = '{"balance": 0.0, "burn_rate": 0.0, "tier": "Pro"}'
    info3 = parse_colab_usage_output(zero_out)
    assert info3.balance_cu == 0.0
    assert info3.burn_rate_cu_per_hr == 0.0

    # Real google-colab-cli output format
    real_cli_out = "Current balance: 599.27 compute units\nUsage rate: 0.00/hr\nActive assignments: 0\n"
    info4 = parse_colab_usage_output(real_cli_out)
    assert info4.balance_cu == pytest.approx(599.27)
    assert info4.burn_rate_cu_per_hr == pytest.approx(0.0)


def test_parse_colab_sessions_output() -> None:
    raw = """
    NAME                 ACCELERATOR   STATUS
    ───────────────────  ───────────   ───────
    orch-ollama-a1b2c3   L4            RUNNING
    forgotten-notebook   A100          RUNNING
    """
    sessions = parse_colab_sessions_output(raw)
    assert len(sessions) == 2
    assert sessions[0].name == "orch-ollama-a1b2c3"
    assert sessions[0].gpu_type == "L4"
    assert sessions[1].name == "forgotten-notebook"
    assert sessions[1].gpu_type == "A100"


def test_ssh_key_and_remote_agent_valid_syntax(tmp_path: Path) -> None:
    km = SSHKeyManager(ssh_dir=tmp_path / "ssh")
    auth_line = km.get_restricted_authorized_keys_line()
    assert auth_line.startswith('restrict,port-forwarding,permitlisten="127.0.0.1:*" ssh-ed25519 ')

    db = Database(db_path=tmp_path / "test.db")
    profile = db.get_profile("ollama-llm")
    assert profile is not None

    script = build_remote_agent_script(
        profile={
            **profile,
            "gdrive_models": [
                {
                    "name": "flux-schnell",
                    "source": "https://drive.google.com/file/d/1ABC123456789/view?usp=sharing",
                    "source_type": "auto",
                    "target_path": "models/checkpoints/flux.safetensors",
                    "extract": False,
                    "enabled": True,
                }
            ],
        },
        settings={"public_ssh_host": "203.0.113.10", "public_ssh_port": 2222, "rclone_config": "[gdrive]\ntype = drive\n"},
        private_key_pem=km.get_private_key_pem(),
        internal_service_tunnel_port=29101,
        internal_control_tunnel_port=29102,
        control_secret="sec123",
    )
    # Verify generated Python supervisor compiles cleanly with zero syntax issues
    compiled = compile(script, "<remote_agent.py>", "exec")
    assert compiled is not None


def test_gdrive_models_crud_and_live_sync(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(db_path=tmp_path / "gdrive.db")
        db.update_settings({"execution_mode": "mock", "min_balance_reserve_cu": 10.0})
        for p in db.list_profiles():
            p["local_proxy_port"] = 0
            db.upsert_profile(p)

        orch = GPUOrchestrator(db=db)
        orch.ssh_keys = SSHKeyManager(ssh_dir=tmp_path / "ssh")
        app = create_app(orch)

        await orch.start()
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", trust_env=False) as client:
                # 1. Add a Google Drive model to comfyui-studio
                add_resp = await client.post(
                    "/api/v1/profiles/comfyui-studio/models",
                    json={
                        "name": "flux1-schnell",
                        "source": "https://drive.google.com/file/d/1XYZ987654/view?usp=sharing",
                        "source_type": "auto",
                        "target_path": "models/checkpoints/flux1-schnell.safetensors",
                        "extract": False,
                        "enabled": True,
                        "download_now": False,
                    },
                )
                assert add_resp.status_code == 200
                assert len(add_resp.json()["gdrive_models"]) == 1

                # 2. Syncing without auto_wake when GPU is stopped returns 409
                no_wake = await client.post("/api/v1/profiles/comfyui-studio/models/sync", json={"auto_wake": False})
                assert no_wake.status_code == 409

                # 3. Syncing with auto_wake=True wakes GPU and downloads model over control tunnel
                sync_resp = await client.post("/api/v1/profiles/comfyui-studio/models/sync", json={"auto_wake": True})
                assert sync_resp.status_code == 200
                body = sync_resp.json()
                assert body["ok"] is True
                assert body["results"][0]["name"] == "flux1-schnell"
                assert body["results"][0]["status"] == "ready"

                # 4. Delete model from manifest
                del_resp = await client.delete("/api/v1/profiles/comfyui-studio/models/flux1-schnell")
                assert del_resp.status_code == 200
                assert del_resp.json()["gdrive_models"] == []
        finally:
            await orch.shutdown()

    asyncio.run(_run())


def test_auto_wake_proxy_and_lifecycle(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(db_path=tmp_path / "orch.db")
        db.update_settings({"execution_mode": "mock", "min_balance_reserve_cu": 15.0})

        # Assign free ports to avoid colliding with real local services (like local Ollama on 11434)
        test_proxy_port = allocate_free_loopback_port()
        for p in db.list_profiles():
            p["local_proxy_port"] = test_proxy_port if p["id"] == "ollama-llm" else 0
            db.upsert_profile(p)

        orch = GPUOrchestrator(db=db)
        orch.ssh_keys = SSHKeyManager(ssh_dir=tmp_path / "ssh")
        await orch.start()
        try:
            assert orch.get_active_session("ollama-llm") is None

            # External client sends request directly to the local proxy port while GPU is STOPPED!
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                resp = await client.get(f"http://127.0.0.1:{test_proxy_port}/api/tags")
                assert resp.status_code == 200
                body = resp.json()
                assert "models" in body

            # Session must now be READY and have recorded 1 request
            sess = orch.get_active_session("ollama-llm")
            assert sess is not None
            assert sess.status == "READY"
            assert sess.gpu_type == "L4"
            assert sess.requests_served >= 1

            # Graceful stop saves cache and tears down runtime
            stop_res = await orch.stop_profile("ollama-llm", reason="test_done")
            assert stop_res["stopped"] is True
            assert orch.get_active_session("ollama-llm") is None
        finally:
            await orch.shutdown()

    asyncio.run(_run())


def test_rest_api_and_budget_circuit_breaker(tmp_path: Path) -> None:
    async def _run() -> None:
        db = Database(db_path=tmp_path / "api.db")
        db.update_settings({"execution_mode": "mock", "min_balance_reserve_cu": 25.0})
        for p in db.list_profiles():
            p["local_proxy_port"] = 0
            db.upsert_profile(p)

        orch = GPUOrchestrator(db=db)
        orch.ssh_keys = SSHKeyManager(ssh_dir=tmp_path / "ssh")
        app = create_app(orch)

        await orch.start()
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", trust_env=False) as client:
                # 1. Healthcheck, Dashboard & HTML UI load cleanly
                hlth = await client.get("/api/v1/health")
                assert hlth.status_code == 200
                assert hlth.json()["status"] == "ok"
                ui = await client.get("/")
                assert ui.status_code == 200
                dash = await client.get("/api/v1/dashboard")
                assert dash.status_code == 200
                assert dash.json()["mode"] == "mock"

                # 2. Batch job executes
                job_resp = await client.post(
                    "/api/v1/jobs",
                    json={"gpu_type": "L4", "script_code": "print('hello cuda')", "wait": True},
                )
                assert job_resp.status_code == 200
                assert job_resp.json()["status"] == "SUCCEEDED"

                # 3. Warm python-compute job path (verifies json serialization & active_connections)
                ensure_res = await client.post("/api/v1/profiles/python-compute/ensure")
                assert ensure_res.status_code == 200
                warm_job = await client.post(
                    "/api/v1/jobs",
                    json={"gpu_type": "T4", "profile_id": "python-compute", "script_code": "print(42)", "wait": True},
                )
                assert warm_job.status_code == 200
                assert warm_job.json()["status"] == "SUCCEEDED"

                # Active connection prevents idle_elapsed from growing
                orch.adjust_active_connections("python-compute", +1)
                sess_dict = orch.get_active_session("python-compute").to_dict(300, 7200)  # type: ignore[union-attr]
                assert sess_dict["active_connections"] == 1
                assert sess_dict["idle_elapsed_sec"] == 0.0
                orch.adjust_active_connections("python-compute", -1)
                await client.post("/api/v1/profiles/python-compute/stop")

                # 4. Settings validation rejects invalid port / mode
                bad_settings = await client.put("/api/v1/settings", json={"public_ssh_port": 99999})
                assert bad_settings.status_code == 422
                bad_mode = await client.put("/api/v1/settings", json={"execution_mode": "invalid"})
                assert bad_mode.status_code == 422

                # 5. Drop mock balance below reserve (25 CU) -> circuit breaker blocks GPU startup!
                await client.post("/api/v1/usage/mock-balance", json={"balance_cu": 10.0})
                blocked = await client.post("/api/v1/profiles/ollama-llm/ensure")
                assert blocked.status_code == 503
                assert "резерва" in blocked.json()["detail"]
        finally:
            await orch.shutdown()

    asyncio.run(_run())
