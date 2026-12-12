from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.orchestrator import GPUOrchestrator


class AutoWakeProxyManager:
    """
    Binds local TCP gateway ports (e.g., 11434 for Ollama, 8188 for ComfyUI, 8190 for Blender)
    on the Ubuntu mini-server so any local or LAN application can talk to Colab GPUs transparently.

    When traffic arrives on a profile's local port:
    - If the Colab GPU session is sleeping and `auto_wake_on_traffic` is True, the proxy holds
      the incoming socket, automatically provisions the Colab GPU + Reverse SSH tunnel, and
      then streams bytes bidirectionally.
    - Every packet resets the profile's idle countdown timer (`idle_ttl_sec`).
    """

    def __init__(self, orchestrator: GPUOrchestrator, bind_host: str = "0.0.0.0") -> None:
        self.orchestrator = orchestrator
        self.bind_host = bind_host
        self._servers: dict[str, tuple[int, asyncio.AbstractServer]] = {}
        self._bind_errors: dict[str, str] = {}

    async def sync_listeners(self) -> None:
        profiles = self.orchestrator.db.list_profiles()
        desired: dict[str, int] = {
            p["id"]: int(p["local_proxy_port"])
            for p in profiles
            if int(p.get("local_proxy_port") or 0) > 0
        }

        # Close removed or changed listeners
        for pid in list(self._servers.keys()):
            port, srv = self._servers[pid]
            if desired.get(pid) != port:
                srv.close()
                await srv.wait_closed()
                del self._servers[pid]
                self._bind_errors.pop(pid, None)

        # Start new listeners
        for pid, port in desired.items():
            if pid in self._servers:
                continue
            try:
                srv = await asyncio.start_server(
                    lambda r, w, profile_id=pid: self._handle_client(profile_id, r, w),
                    host=self.bind_host,
                    port=port,
                )
                self._servers[pid] = (port, srv)
                self._bind_errors.pop(pid, None)
            except OSError as exc:
                err_msg = f"Port {port} unavailable: {exc}"
                self._bind_errors[pid] = err_msg
                self.orchestrator.db.log_event("WARN", "proxy", f"[{pid}] {err_msg}")

    async def stop_all(self) -> None:
        for _, srv in list(self._servers.values()):
            srv.close()
            await srv.wait_closed()
        self._servers.clear()

    def get_proxy_status(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for pid, (port, _) in self._servers.items():
            out[pid] = {"listening": True, "port": port, "error": None}
        for pid, err in self._bind_errors.items():
            out[pid] = {"listening": False, "port": None, "error": err}
        return out

    async def _handle_client(
        self,
        profile_id: str,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        profile = self.orchestrator.db.get_profile(profile_id)
        if not profile:
            client_writer.close()
            return

        session = self.orchestrator.get_active_session(profile_id)
        if (session is None or session.status != "READY") and not profile.get("auto_wake_on_traffic", True):
            await self._write_http_error(
                client_writer,
                503,
                {"error": "GPU runtime is STOPPED and auto_wake_on_traffic is disabled", "profile_id": profile_id},
            )
            return

        try:
            ready_session = await self.orchestrator.ensure_profile_ready(profile_id, trigger="auto_wake_proxy")
        except Exception as exc:
            await self._write_http_error(
                client_writer,
                502,
                {"error": f"Failed to provision Colab GPU for '{profile_id}': {exc}"},
            )
            return

        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", ready_session.internal_service_tunnel_port),
                timeout=10.0,
            )
        except Exception as exc:
            await self._write_http_error(
                client_writer,
                502,
                {"error": f"Tunnel port unreachable for '{profile_id}': {exc}"},
            )
            return

        self.orchestrator.record_traffic(profile_id, count_request=True)
        self.orchestrator.adjust_active_connections(profile_id, +1)

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    chunk = await src.read(65536)
                    if not chunk:
                        break
                    self.orchestrator.record_traffic(profile_id, count_request=False)
                    dst.write(chunk)
                    await dst.drain()
            except Exception:
                pass
            finally:
                try:
                    if dst.can_write_eof():
                        dst.write_eof()
                except Exception:
                    pass

        try:
            await asyncio.gather(
                pipe(client_reader, upstream_writer),
                pipe(upstream_reader, client_writer),
                return_exceptions=True,
            )
        finally:
            self.orchestrator.adjust_active_connections(profile_id, -1)
            for w in (upstream_writer, client_writer):
                try:
                    w.close()
                except Exception:
                    pass

    @staticmethod
    async def _write_http_error(writer: asyncio.StreamWriter, status_code: int, body_obj: dict[str, Any]) -> None:
        reason = {502: "Bad Gateway", 503: "Service Unavailable"}.get(status_code, "Error")
        payload = json.dumps(body_obj).encode("utf-8")
        try:
            writer.write(
                (
                    f"HTTP/1.1 {status_code} {reason}\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(payload)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                + payload
            )
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
