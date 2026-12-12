from __future__ import annotations

import base64
import json
from typing import Any


def build_remote_agent_script(
    *,
    profile: dict[str, Any],
    settings: dict[str, Any],
    private_key_pem: str,
    internal_service_tunnel_port: int,
    internal_control_tunnel_port: int,
    remote_control_port: int = 19090,
    control_secret: str = "",
) -> str:
    """
    Generates a self-contained Python supervisor that runs inside the Google Colab GPU VM.

    Responsibilities inside Colab:
    1. Prepare fast-cache directory (`/content/drive/MyDrive/<gdrive_cache_dir>/<profile_id>` if Drive is mounted,
       or `/content/cache/<profile_id>` fallback) and unpack `.tar.zst` state snapshot if enabled.
    2. Run the profile's `bootstrap_script` (starts Ollama / ComfyUI / Blender / custom service).
    3. Write ephemeral SSH key into RAM (`/dev/shm`) and keep a persistent Reverse SSH tunnel alive
       back to `<public_ssh_host>:<public_ssh_port>`, forwarding BOTH:
         - Ubuntu `127.0.0.1:<internal_service_tunnel_port>` -> Colab `127.0.0.1:<remote_service_port>`
         - Ubuntu `127.0.0.1:<internal_control_tunnel_port>` -> Colab `127.0.0.1:<remote_control_port>`
       (Requires only ONE single PAT port on the user's home router!)
    4. Expose `/heartbeat` (returns live `nvidia-smi` GPU telemetry) and `/prepare-stop` (runs `pre_stop_script`
       and saves cache archive).
    5. Run Dead Man's Switch: if no `/heartbeat` arrives within `deadman_timeout_sec` or `max_runtime_sec` expires,
       save cache and call `google.colab.runtime.unassign()` to immediately terminate billing.
    """
    config_payload = {
        "profile_id": profile["id"],
        "remote_service_port": int(profile["remote_service_port"]),
        "remote_control_port": int(remote_control_port),
        "internal_service_tunnel_port": int(internal_service_tunnel_port),
        "internal_control_tunnel_port": int(internal_control_tunnel_port),
        "public_ssh_host": settings.get("public_ssh_host", ""),
        "public_ssh_port": int(settings.get("public_ssh_port", 2222)),
        "ssh_tunnel_user": settings.get("ssh_tunnel_user", "colabtunnel"),
        "deadman_timeout_sec": int(settings.get("deadman_timeout_sec", 300)),
        "max_runtime_sec": int(profile.get("max_runtime_sec", 7200)),
        "use_gdrive_cache": bool(profile.get("use_gdrive_cache", True)),
        "gdrive_cache_dir": settings.get("gdrive_cache_dir", "colab-gpu-cache"),
        "cache_subdirs": profile.get("cache_subdirs", []),
        "archive_env": bool(profile.get("archive_env", False)),
        "bootstrap_script": profile.get("bootstrap_script", ""),
        "pre_stop_script": profile.get("pre_stop_script", ""),
        "env_vars": profile.get("env_vars", {}),
        "gdrive_models": profile.get("gdrive_models", []),
        "rclone_config_b64": base64.b64encode((settings.get("rclone_config") or "").encode("utf-8")).decode("ascii"),
        "private_key_b64": base64.b64encode(private_key_pem.encode("utf-8")).decode("ascii"),
        "control_secret": control_secret,
    }
    encoded_cfg = base64.b64encode(json.dumps(config_payload).encode("utf-8")).decode("ascii")

    return f'''#!/usr/bin/env python3
import base64
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CFG = json.loads(base64.b64decode("{encoded_cfg}").decode("utf-8"))
START_TS = time.time()
LAST_HEARTBEAT_TS = time.time()
STOPPING = False
TUNNEL_PROC = None
BOOTSTRAP_STATUS = "running"
BOOTSTRAP_ERROR = ""
MODELS_STATUS = {{}}


def log(msg: str) -> None:
    print(f"[colab-agent {{time.strftime('%H:%M:%S')}}] {{msg}}", flush=True)


def resolve_cache_root() -> tuple[str, bool]:
    pid = CFG["profile_id"]
    gdrive_ok = bool(CFG["use_gdrive_cache"] and os.path.isdir("/content/drive/MyDrive"))
    if gdrive_ok:
        root = os.path.join("/content/drive/MyDrive", CFG["gdrive_cache_dir"], pid)
    else:
        root = os.path.join("/content/.colab_cache", pid)
    os.makedirs(root, exist_ok=True)
    for sub in CFG.get("cache_subdirs", []):
        os.makedirs(os.path.join(root, sub), exist_ok=True)
    return root, gdrive_ok


CACHE_ROOT, GDRIVE_MOUNTED = resolve_cache_root()
ARCHIVE_PATH = os.path.join(CACHE_ROOT, "workspace_snapshot.tar.gz")


def restore_snapshot_if_needed() -> None:
    if CFG.get("archive_env") and os.path.isfile(ARCHIVE_PATH):
        log(f"Restoring cached workspace snapshot from {{ARCHIVE_PATH}}...")
        subprocess.run(["tar", "-xzf", ARCHIVE_PATH, "-C", "/"], check=False)


def _detect_gdrive_source_type(source: str, explicit_type: str = "auto") -> str:
    st = (explicit_type or "auto").strip().lower()
    if st in ("file", "folder", "rclone", "mydrive"):
        return st
    s = source.strip()
    if s.startswith("/content/drive/MyDrive") or s.startswith("MyDrive/"):
        return "mydrive"
    if ":" in s and not s.startswith(("http://", "https://")):
        return "rclone"
    if "/folders/" in s or "drive/folders" in s:
        return "folder"
    return "file"


def _ensure_gdown() -> None:
    if shutil.which("gdown"):
        return
    log("Installing gdown for Google Drive downloads...")
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "gdown"], check=True)


def _ensure_rclone() -> str:
    if not shutil.which("rclone"):
        log("Installing rclone for private Google Drive sync...")
        subprocess.run(["bash", "-c", "curl -fsSL https://rclone.org/install.sh | bash"], check=True)
    shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") else "/tmp"
    cfg_path = os.path.join(shm_dir, f".rclone_{{os.getpid()}}.conf")
    raw_b64 = CFG.get("rclone_config_b64") or ""
    if not raw_b64:
        raise RuntimeError("rclone_config не задан в настройках оркестратора")
    with open(cfg_path, "wb") as rf:
        rf.write(base64.b64decode(raw_b64))
    os.chmod(cfg_path, stat.S_IRUSR | stat.S_IWUSR)
    return cfg_path


def _extract_if_archive(file_path: str) -> None:
    low = file_path.lower()
    parent = os.path.dirname(file_path) or CACHE_ROOT
    if low.endswith((".tar.gz", ".tgz")):
        subprocess.run(["tar", "-xzf", file_path, "-C", parent], check=True)
    elif low.endswith(".tar.xz"):
        subprocess.run(["tar", "-xJf", file_path, "-C", parent], check=True)
    elif low.endswith(".tar.zst"):
        subprocess.run(["tar", "--zstd", "-xf", file_path, "-C", parent], check=True)
    elif low.endswith(".zip"):
        import zipfile
        with zipfile.ZipFile(file_path, "r") as zf:
            zf.extractall(parent)


def download_gdrive_model(item: dict) -> dict:
    name = str(item.get("name") or item.get("source") or "model")
    source = str(item.get("source") or "").strip()
    if not source:
        return {{"name": name, "status": "error", "error": "empty source"}}

    rel_target = str(item.get("target_path") or "").strip()
    if not rel_target:
        rel_target = os.path.join("models", name)
    dest = rel_target if os.path.isabs(rel_target) else os.path.join(CACHE_ROOT, rel_target)
    stype = _detect_gdrive_source_type(source, str(item.get("source_type") or "auto"))
    force = bool(item.get("force", False))
    extract = bool(item.get("extract", False))

    MODELS_STATUS[name] = {{"status": "downloading", "source_type": stype, "target": dest, "error": ""}}
    t0 = time.time()
    try:
        if not force:
            if stype == "folder" and os.path.isdir(dest) and any(os.scandir(dest)):
                res = {{"name": name, "status": "cached", "source_type": stype, "target": dest, "skipped": True}}
                MODELS_STATUS[name] = res
                return res
            if stype != "folder" and os.path.isfile(dest) and os.path.getsize(dest) > 0:
                res = {{"name": name, "status": "cached", "source_type": stype, "target": dest, "skipped": True, "size_mb": round(os.path.getsize(dest) / 1048576, 1)}}
                MODELS_STATUS[name] = res
                return res

        if stype == "folder":
            os.makedirs(dest, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dest) or CACHE_ROOT, exist_ok=True)

        if stype == "mydrive":
            src_abs = source if source.startswith("/") else os.path.join("/content/drive", source)
            if not os.path.exists(src_abs):
                raise FileNotFoundError(f"Путь {{src_abs}} не найден (проверьте монтирование Google Drive)")
            if os.path.isdir(src_abs):
                shutil.copytree(src_abs, dest, dirs_exist_ok=True)
            else:
                shutil.copy2(src_abs, dest)
        elif stype == "rclone":
            cfg_path = _ensure_rclone()
            is_dir_dest = dest.endswith("/") or os.path.isdir(dest)
            subcmd = "copy" if is_dir_dest else "copyto"
            subprocess.run(
                ["rclone", subcmd, "--config", cfg_path, "--transfers=8", "--fast-list", source, dest],
                check=True,
            )
        elif stype == "folder":
            _ensure_gdown()
            subprocess.run(["gdown", "--folder", "--remaining-ok", source, "-O", dest], check=True)
        else:
            _ensure_gdown()
            subprocess.run(["gdown", "--fuzzy", source, "-O", dest], check=True)

        if extract and os.path.isfile(dest):
            log(f"Extracting archive {{dest}}...")
            _extract_if_archive(dest)

        size_mb = round(os.path.getsize(dest) / 1048576, 1) if os.path.isfile(dest) else None
        res = {{
            "name": name,
            "status": "ready",
            "source_type": stype,
            "target": dest,
            "skipped": False,
            "size_mb": size_mb,
            "duration_sec": round(time.time() - t0, 2),
        }}
        MODELS_STATUS[name] = res
        log(f"GDrive model '{{name}}' ready at {{dest}} ({{res['duration_sec']}}s)")
        return res
    except Exception as exc:
        err_msg = str(exc)[-600:]
        res = {{"name": name, "status": "error", "source_type": stype, "target": dest, "error": err_msg}}
        MODELS_STATUS[name] = res
        log(f"ERROR downloading GDrive model '{{name}}': {{err_msg}}")
        return res


def sync_all_gdrive_models(items: list | None = None) -> list:
    models = CFG.get("gdrive_models", []) if items is None else items
    results = []
    for item in models:
        if not item.get("enabled", True):
            continue
        results.append(download_gdrive_model(item))
    return results


def save_snapshot_and_hooks() -> dict:
    t0 = time.time()
    env = os.environ.copy()
    env["CACHE_ROOT"] = CACHE_ROOT
    for k, v in CFG.get("env_vars", {{}}).items():
        env[str(k)] = str(v)

    pre_stop = (CFG.get("pre_stop_script") or "").strip()
    if pre_stop:
        log("Running pre_stop_script...")
        subprocess.run(["bash", "-c", pre_stop], env=env, check=False, timeout=120)

    if CFG.get("archive_env") and os.path.isdir("/content/workspace_persist"):
        log(f"Saving workspace snapshot to {{ARCHIVE_PATH}}...")
        subprocess.run(
            ["tar", "-czf", ARCHIVE_PATH, "-C", "/", "content/workspace_persist"],
            check=False,
            timeout=180,
        )
    return {{"saved": True, "cache_root": CACHE_ROOT, "duration_sec": round(time.time() - t0, 2)}}


def query_gpu_telemetry() -> dict:
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            parts = [p.strip() for p in proc.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 5:
                return {{
                    "gpu_name": parts[0],
                    "gpu_util_pct": float(parts[1]),
                    "vram_used_mb": float(parts[2]),
                    "vram_total_mb": float(parts[3]),
                    "temp_c": float(parts[4]),
                }}
    except Exception:
        pass
    return {{"gpu_name": "Unknown/CPU", "gpu_util_pct": 0.0, "vram_used_mb": 0.0, "vram_total_mb": 0.0, "temp_c": 0.0}}


def self_unassign_colab(reason: str) -> None:
    global STOPPING
    if STOPPING:
        return
    STOPPING = True
    log(f"Triggering Colab self-shutdown: {{reason}}")
    try:
        save_snapshot_and_hooks()
    except Exception as exc:
        log(f"Snapshot warning: {{exc}}")
    try:
        from google.colab import runtime  # type: ignore
        runtime.unassign()
    except Exception as exc:
        log(f"runtime.unassign() unavailable ({{exc}}), terminating process.")
        os._exit(0)


def tunnel_keepalive_loop() -> None:
    global TUNNEL_PROC
    host = (CFG.get("public_ssh_host") or "").strip()
    if not host:
        log("WARNING: public_ssh_host is empty; reverse SSH tunnel not started.")
        return

    shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") else "/tmp"
    key_path = os.path.join(shm_dir, f".colab_tun_{{os.getpid()}}")
    with open(key_path, "wb") as kf:
        kf.write(base64.b64decode(CFG["private_key_b64"]))
    os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)

    cmd = [
        "ssh",
        "-N",
        "-T",
        "-i", key_path,
        "-p", str(CFG["public_ssh_port"]),
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-R", f"127.0.0.1:{{CFG['internal_service_tunnel_port']}}:127.0.0.1:{{CFG['remote_service_port']}}",
        "-R", f"127.0.0.1:{{CFG['internal_control_tunnel_port']}}:127.0.0.1:{{CFG['remote_control_port']}}",
        f"{{CFG['ssh_tunnel_user']}}@{{host}}",
    ]

    while not STOPPING:
        log(f"Connecting Reverse SSH tunnel to {{host}}:{{CFG['public_ssh_port']}}...")
        TUNNEL_PROC = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _, stderr = TUNNEL_PROC.communicate()
        if STOPPING:
            break
        log(f"Reverse SSH tunnel dropped ({{stderr.strip()[-200:]}}). Reconnecting in 4s...")
        time.sleep(4)


def deadman_watchdog_loop() -> None:
    timeout_sec = max(60, int(CFG["deadman_timeout_sec"]))
    max_rt = max(300, int(CFG["max_runtime_sec"]))
    while not STOPPING:
        time.sleep(10)
        now = time.time()
        if now - LAST_HEARTBEAT_TS > timeout_sec:
            self_unassign_colab(f"Dead-man switch: no heartbeat for {{int(now - LAST_HEARTBEAT_TS)}}s")
            break
        if now - START_TS > max_rt:
            self_unassign_colab(f"Max session runtime ({{max_rt}}s) reached")
            break


class ControlHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _check_auth(self) -> bool:
        expected = CFG.get("control_secret", "")
        if not expected:
            return True
        return self.headers.get("X-Control-Secret", "") == expected

    def do_GET(self):
        global LAST_HEARTBEAT_TS
        if not self._check_auth():
            self.send_response(403); self.end_headers(); return
        if self.path == "/heartbeat":
            LAST_HEARTBEAT_TS = time.time()
            payload = {{
                "ok": True,
                "profile_id": CFG["profile_id"],
                "uptime_sec": round(time.time() - START_TS, 1),
                "cache_root": CACHE_ROOT,
                "gdrive_mounted": GDRIVE_MOUNTED,
                "bootstrap_status": BOOTSTRAP_STATUS,
                "bootstrap_error": BOOTSTRAP_ERROR,
                "models_status": MODELS_STATUS,
                "gpu": query_gpu_telemetry(),
            }}
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if not self._check_auth():
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/prepare-stop":
            info = save_snapshot_and_hooks()
            data = json.dumps(info).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/download-gdrive":
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else "{{}}"
            req = json.loads(raw_body or "{{}}")
            if "models" in req and isinstance(req["models"], list):
                results = sync_all_gdrive_models(req["models"])
            elif "source" in req:
                results = [download_gdrive_model(req)]
            else:
                results = sync_all_gdrive_models()
            ok = all(r.get("status") in ("ready", "cached") for r in results)
            data = json.dumps({{"ok": ok, "results": results}}).encode("utf-8")
            self.send_response(200 if ok else 500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


def run_bootstrap() -> None:
    global BOOTSTRAP_STATUS, BOOTSTRAP_ERROR
    try:
        os.makedirs("/content/workspace_persist", exist_ok=True)
        restore_snapshot_if_needed()
        if CFG.get("gdrive_models"):
            log(f"Syncing {{len(CFG['gdrive_models'])}} Google Drive model(s)...")
            sync_all_gdrive_models()
        script = (CFG.get("bootstrap_script") or "").strip()
        if script:
            env = os.environ.copy()
            env["CACHE_ROOT"] = CACHE_ROOT
            for k, v in CFG.get("env_vars", {{}}).items():
                env[str(k)] = str(v)
            log("Executing profile bootstrap_script...")
            proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True)
            if proc.returncode != 0:
                BOOTSTRAP_STATUS = "failed"
                combined = ((proc.stdout or "") + "\\n" + (proc.stderr or "")).strip()
                BOOTSTRAP_ERROR = (combined or f"exit code {{proc.returncode}}")[-2000:]
                log(f"ERROR: bootstrap_script failed: {{BOOTSTRAP_ERROR}}")
                return
            log("Profile bootstrap_script completed.")
        BOOTSTRAP_STATUS = "ready"
    except Exception as exc:
        BOOTSTRAP_STATUS = "failed"
        BOOTSTRAP_ERROR = str(exc)[-2000:]
        log(f"ERROR: bootstrap exception: {{exc}}")


def main() -> None:
    log(f"Starting Colab GPU Remote Agent for profile '{{CFG['profile_id']}}' (CACHE_ROOT={{CACHE_ROOT}}, gdrive={{GDRIVE_MOUNTED}})")
    server = ThreadingHTTPServer(("127.0.0.1", int(CFG["remote_control_port"])), ControlHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=tunnel_keepalive_loop, daemon=True).start()
    threading.Thread(target=deadman_watchdog_loop, daemon=True).start()

    run_bootstrap()
    log(f"Remote Agent loop active (bootstrap_status={{BOOTSTRAP_STATUS}}).")
    while not STOPPING:
        time.sleep(5)


if __name__ == "__main__":
    main()
'''
