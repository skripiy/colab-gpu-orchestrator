#!/usr/bin/env bash
# Полная установка Colab GPU Orchestrator на Ubuntu 24.04 LTS
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Пожалуйста, запустите установщик через sudo: sudo bash deploy/install_ubuntu24.sh"
  exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-root}"
RUN_HOME="$(getent passwd "${RUN_USER}" | cut -d: -f6)"
PORT="${ORCH_PORT:-8080}"

echo "=== [1/5] Установка системных пакетов Ubuntu 24.04 ==="
apt-get update -qq
apt-get install -y python3 python3-venv python3-pip openssh-server curl git tar zstd

systemctl enable --now ssh

echo "=== [2/5] Установка uv и официального google-colab-cli ==="
sudo -u "${RUN_USER}" bash -c '
  if ! command -v uv >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/uv" ]; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
  export PATH="$HOME/.local/bin:$PATH"
  uv tool install --upgrade google-colab-cli
'

if [ -x "${RUN_HOME}/.local/bin/colab" ]; then
  ln -sf "${RUN_HOME}/.local/bin/colab" /usr/local/bin/colab
  echo "[+] google-colab-cli доступен по пути /usr/local/bin/colab"
fi

echo "=== [3/5] Создание Python-окружения оркестратора ==="
sudo -u "${RUN_USER}" bash -c "
  cd '${APP_DIR}'
  python3 -m venv .venv
  ./.venv/bin/pip install --upgrade pip -q
  ./.venv/bin/pip install -r requirements.txt -q
"

echo "=== [4/5] Генерация ключа Reverse-SSH и настройка пользователя colabtunnel ==="
AUTH_LINE="$(sudo -u "${RUN_USER}" "${APP_DIR}/.venv/bin/python" -c "
import sys; sys.path.insert(0, '${APP_DIR}')
from app.ssh_manager import SSHKeyManager
print(SSHKeyManager().get_restricted_authorized_keys_line())
")"

bash "${APP_DIR}/deploy/setup_tunnel_user.sh" "colabtunnel" "${AUTH_LINE}"

echo "=== [5/5] Регистрация systemd-сервиса colab-gpu-orchestrator ==="
cat <<EOF > /etc/systemd/system/colab-gpu-orchestrator.service
[Unit]
Description=Colab GPU Orchestrator & Auto-Wake Local Gateway
After=network-online.target ssh.service
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}
Environment="PATH=${RUN_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin"
Environment="COLAB_ORCH_MODE=auto"
Environment="COLAB_CLI_BIN=/usr/local/bin/colab"
ExecStart=${APP_DIR}/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port ${PORT}
Restart=always
RestartSec=5
# Даём до 90 сек на сохранение кэша и гарантированное выполнение `colab stop` при перезагрузке сервера
TimeoutStopSec=90

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now colab-gpu-orchestrator.service

LAN_IP="$(hostname -I | awk '{print $1}')"
echo ""
echo "=================================================================="
echo "✅ Colab GPU Orchestrator установлен и запущен!"
echo "🌐 Веб-панель управления: http://${LAN_IP}:${PORT}"
echo ""
echo "ОСТАЛОСЬ 2 ШАГА:"
echo "1. Авторизуйте Google-аккаунт с подпиской Gemini / Colab Pro под пользователем ${RUN_USER}:"
echo "     colab usage"
echo "   (пройдите одноразовый OAuth вход в Google)"
echo ""
echo "2. На роутере с белым IP добавьте правило PAT (Port Forwarding):"
echo "     Внешний TCP порт 2222  --->  ${LAN_IP}:22"
echo "   Если на Ubuntu включён ufw, разрешите SSH и порты шлюза для локальной сети:"
echo "     sudo ufw allow 22/tcp"
echo "     sudo ufw allow from 192.168.0.0/16 to any port ${PORT},11434,8188,8190,8195 proto tcp"
echo "   Затем укажите ваш белый IP во вкладке «Сеть (Router PAT / SSH)» веб-панели"
echo "   и переключите режим в LIVE (или оставьте Auto)."
echo "=================================================================="
