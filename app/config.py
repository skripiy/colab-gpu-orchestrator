from __future__ import annotations

import os
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("COLAB_ORCH_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "orchestrator.db"
SSH_DIR = DATA_DIR / "ssh"
JOBS_DIR = DATA_DIR / "jobs"

# Approximate Google Colab Compute Unit burn rates per hour (used as fallback estimate
# between live `colab usage` snapshots).
DEFAULT_GPU_BURN_RATES: dict[str, float] = {
    "T4": 1.96,
    "L4": 4.82,
    "G4": 5.20,
    "A100": 11.78,
    "H100": 26.50,
    "CPU": 0.08,
}

DEFAULT_SETTINGS: dict[str, Any] = {
    # Mode: "auto" (uses google-colab-cli if installed on Linux/macOS, else mock), "live", or "mock"
    "execution_mode": os.environ.get("COLAB_ORCH_MODE", "auto"),
    "colab_cli_bin": os.environ.get("COLAB_CLI_BIN", "colab"),
    "api_token": "",  # Optional Bearer/X-API-Key token for external local apps
    # Router PAT / Reverse SSH configuration (Colab VM -> Router Public IP:PAT_PORT -> Ubuntu:22)
    "public_ssh_host": "",
    "public_ssh_port": 2222,
    "ssh_tunnel_user": "colabtunnel",
    "internal_bind_host": "127.0.0.1",
    "orchestrator_public_callback_port": 18080,  # Tunneled or direct callback port for heartbeats
    # Compute Units & Safety Guards
    "min_balance_reserve_cu": 15.0,
    "max_daily_burn_cu": 60.0,
    "usage_poll_interval_sec": 120,
    "auto_kill_zombies": False,
    "deadman_timeout_sec": 300,
    "cold_start_timeout_sec": 240,
    # Google Drive fast-cache root inside Colab (`/content/drive/MyDrive/<gdrive_cache_dir>`)
    "gdrive_cache_dir": "colab-gpu-cache",
    # Optional rclone.conf content for downloading from PRIVATE Google Drive folders without public links
    "rclone_config": "",
}

DEFAULT_PROFILES: list[dict[str, Any]] = [
    {
        "id": "ollama-llm",
        "name": "Ollama LLM Inference (OpenAI / Ollama API)",
        "category": "llm",
        "description": "Поднимает приватный сервер Ollama на L4/T4, кэширует веса моделей на Google Drive и пробрасывает стандартный порт 11434 в локальную сеть.",
        "gpu_chain": ["L4", "T4"],
        "high_mem": False,
        "local_proxy_port": 11434,
        "auto_wake_on_traffic": True,
        "remote_service_port": 11434,
        "healthcheck_path": "/api/tags",
        "idle_ttl_sec": 300,
        "max_runtime_sec": 7200,
        "use_gdrive_cache": True,
        "cache_subdirs": ["ollama_models"],
        "archive_env": False,
        "gdrive_models": [],
        "bootstrap_script": """#!/usr/bin/env bash
set -euo pipefail
export OLLAMA_HOST="127.0.0.1:11434"
export OLLAMA_MODELS="${CACHE_ROOT}/ollama_models"
mkdir -p "${OLLAMA_MODELS}"

if ! command -v ollama >/dev/null 2>&1; then
  if ! command -v zstd >/dev/null 2>&1; then
    apt-get update -qq && apt-get install -y -qq zstd pciutils >/dev/null 2>&1 || true
  fi
  curl -fsSL https://ollama.com/install.sh | sh
fi

nohup ollama serve > /tmp/ollama.log 2>&1 &
sleep 3
# Предзагрузка модели по умолчанию, если кэш пуст (можно поменять на qwen2.5:14b / llama3.1)
if [ -n "${DEFAULT_OLLAMA_MODEL:-}" ]; then
  ollama pull "${DEFAULT_OLLAMA_MODEL}"
fi
""",
        "pre_stop_script": """#!/usr/bin/env bash
sync || true
""",
        "env_vars": {"DEFAULT_OLLAMA_MODEL": "qwen2.5:14b"},
    },
    {
        "id": "comfyui-studio",
        "name": "ComfyUI Generative Studio (Фото / Видео)",
        "category": "media",
        "description": "Разворачивает ComfyUI с быстрым кэшем моделей (Flux.1 Schnell, Wan, LTX) и кастомных нод на Google Drive. Пробрасывает Web UI и API на порт 8188.",
        "gpu_chain": ["L4", "T4"],
        "high_mem": True,
        "local_proxy_port": 8188,
        "auto_wake_on_traffic": True,
        "remote_service_port": 8188,
        "healthcheck_path": "/system_stats",
        "idle_ttl_sec": 420,
        "max_runtime_sec": 10800,
        "use_gdrive_cache": True,
        "cache_subdirs": ["models", "output", "user_workflows"],
        "archive_env": True,
        "gdrive_models": [],
        "bootstrap_script": """#!/usr/bin/env bash
set -euo pipefail
export HF_HUB_ENABLE_HF_TRANSFER=1

if [ ! -d /content/ComfyUI ]; then
  git clone --depth 1 https://github.com/comfyanonymous/ComfyUI.git /content/ComfyUI
fi

mkdir -p "${CACHE_ROOT}/models/checkpoints" "${CACHE_ROOT}/models/unet" "${CACHE_ROOT}/models/clip" "${CACHE_ROOT}/models/vae" "${CACHE_ROOT}/output" "${CACHE_ROOT}/user_workflows"
rm -rf /content/ComfyUI/output
ln -sfn "${CACHE_ROOT}/output" /content/ComfyUI/output

cat << EOF > /content/ComfyUI/extra_model_paths.yaml
gdrive_cache:
  base_path: ${CACHE_ROOT}/models
  checkpoints: checkpoints
  diffusion_models: unet
  text_encoders: clip
  vae: vae
EOF

pip install -q -r /content/ComfyUI/requirements.txt hf_transfer
nohup python3 /content/ComfyUI/main.py --listen 127.0.0.1 --port 8188 --extra-model-paths-config /content/ComfyUI/extra_model_paths.yaml > /tmp/comfyui.log 2>&1 &
""",
        "pre_stop_script": """#!/usr/bin/env bash
cp -r /content/ComfyUI/user/* "${CACHE_ROOT}/user_workflows/" 2>/dev/null || true
sync || true
""",
        "env_vars": {"HF_HUB_ENABLE_HF_TRANSFER": "1"},
    },
    {
        "id": "blender-optix",
        "name": "Blender Cycles OptiX Render Worker",
        "category": "render",
        "description": "Headless Blender 4.x с рендерингом на NVIDIA OptiX + HTTP микросервис приема .blend/Python-сцен с возвратом готовых кадров и MP4.",
        "gpu_chain": ["L4", "A100", "T4"],
        "high_mem": True,
        "local_proxy_port": 8190,
        "auto_wake_on_traffic": True,
        "remote_service_port": 8190,
        "healthcheck_path": "/health",
        "idle_ttl_sec": 240,
        "max_runtime_sec": 7200,
        "use_gdrive_cache": True,
        "cache_subdirs": ["blender_bin", "renders"],
        "archive_env": False,
        "gdrive_models": [],
        "bootstrap_script": """#!/usr/bin/env bash
set -euo pipefail
BLENDER_VER="4.2.3"
BLENDER_ARCHIVE="${CACHE_ROOT}/blender_bin/blender-${BLENDER_VER}-linux-x64.tar.xz"
mkdir -p "${CACHE_ROOT}/blender_bin" "${CACHE_ROOT}/renders"

if [ ! -f "${BLENDER_ARCHIVE}" ]; then
  curl -L "https://download.blender.org/release/Blender4.2/blender-${BLENDER_VER}-linux-x64.tar.xz" -o "${BLENDER_ARCHIVE}"
fi

if [ ! -d /opt/blender ]; then
  mkdir -p /opt/blender
  tar -xf "${BLENDER_ARCHIVE}" -C /opt/blender --strip-components=1
  ln -sf /opt/blender/blender /usr/local/bin/blender
fi

cat << 'EOF' > /tmp/blender_worker.py
import subprocess, tempfile, os, base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","engine":"CYCLES_OPTIX"}')
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        script = payload.get("python_script", "")
        with tempfile.TemporaryDirectory() as tmp:
            script_path = os.path.join(tmp, "scene.py")
            out_path = os.path.join(tmp, "render.png")
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(script.replace("__OUTPUT_PATH__", out_path))
            proc = subprocess.run(
                ["blender", "-b", "-P", script_path, "--", "--cycles-device", "OPTIX"],
                capture_output=True, text=True, timeout=1800
            )
            img_b64 = ""
            if os.path.exists(out_path):
                with open(out_path, "rb") as rf:
                    img_b64 = base64.b64encode(rf.read()).decode("ascii")
            resp = json.dumps({
                "returncode": proc.returncode,
                "stdout": proc.stdout[-4000:],
                "stderr": proc.stderr[-4000:],
                "image_png_base64": img_b64,
            }).encode("utf-8")
            self.send_response(200 if proc.returncode == 0 else 500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(resp)

HTTPServer(("127.0.0.1", 8190), Handler).serve_forever()
EOF
nohup python3 /tmp/blender_worker.py > /tmp/blender_worker.log 2>&1 &
""",
        "pre_stop_script": """#!/usr/bin/env bash
sync || true
""",
        "env_vars": {},
    },
    {
        "id": "python-compute",
        "name": "PyTorch / CUDA Compute & Monte-Carlo API",
        "category": "compute",
        "description": "Универсальный GPU-воркер для произвольных Python/PyTorch/NumPy/CuPy расчетов, бэктестов и ML-задач по HTTP API с кэшем wheel-пакетов.",
        "gpu_chain": ["T4", "L4"],
        "high_mem": False,
        "local_proxy_port": 8195,
        "auto_wake_on_traffic": True,
        "remote_service_port": 8195,
        "healthcheck_path": "/health",
        "idle_ttl_sec": 180,
        "max_runtime_sec": 5400,
        "use_gdrive_cache": True,
        "cache_subdirs": ["pip_cache", "artifacts"],
        "archive_env": False,
        "gdrive_models": [],
        "bootstrap_script": """#!/usr/bin/env bash
set -euo pipefail
export PIP_CACHE_DIR="${CACHE_ROOT}/pip_cache"
mkdir -p "${PIP_CACHE_DIR}" "${CACHE_ROOT}/artifacts"

cat << 'EOF' > /tmp/compute_worker.py
import json, subprocess, sys, tempfile, os, time
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","worker":"pytorch-cuda"}')
        else:
            self.send_response(404); self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        code = body.get("code", "import torch; print(torch.cuda.is_available())")
        packages = body.get("packages", [])
        t0 = time.time()
        if packages:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", *packages], check=False)
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
            f.write(code)
            script_file = f.name
        try:
            proc = subprocess.run([sys.executable, script_file], capture_output=True, text=True, timeout=body.get("timeout", 900))
            res = {
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "duration_sec": round(time.time() - t0, 3),
            }
            self.send_response(200 if proc.returncode == 0 else 500)
        finally:
            if os.path.exists(script_file):
                os.remove(script_file)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(res).encode("utf-8"))

HTTPServer(("127.0.0.1", 8195), Handler).serve_forever()
EOF
nohup python3 /tmp/compute_worker.py > /tmp/compute_worker.log 2>&1 &
""",
        "pre_stop_script": """#!/usr/bin/env bash
sync || true
""",
        "env_vars": {},
    },
]
