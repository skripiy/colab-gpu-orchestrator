#!/usr/bin/env bash
# Установка и запуск Colab GPU Orchestrator в Docker на Ubuntu 24.04 LTS
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Запустите скрипт с правами root: sudo bash deploy/install_docker_ubuntu24.sh"
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "Ошибка: Docker не установлен. Установите Docker Engine + Docker Compose plugin и повторите запуск."
  exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${ORCH_PORT:-8080}"

echo "=== [1/3] Подготовка каталога данных и сборка Docker-образа ==="
mkdir -p "${APP_DIR}/data"
chown -R 1000:1000 "${APP_DIR}/data"

cd "${APP_DIR}"
docker compose up -d --build

echo "=== [2/3] Ожидание старта контейнера и извлечение SSH-ключа туннеля ==="
for i in $(seq 1 20); do
  if docker compose exec -T colab-gpu python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/api/v1/health', timeout=2)" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

AUTH_LINE="$(docker compose exec -T colab-gpu python3 -c "from app.ssh_manager import SSHKeyManager; print(SSHKeyManager().get_restricted_authorized_keys_line())")"

echo "=== [3/3] Настройка изолированного SSH-пользователя colabtunnel на хосте Ubuntu 24 ==="
apt-get update -qq && apt-get install -y -qq openssh-server >/dev/null
systemctl enable --now ssh
bash "${APP_DIR}/deploy/setup_tunnel_user.sh" "colabtunnel" "${AUTH_LINE}"

LAN_IP="$(hostname -I | awk '{print $1}')"
echo ""
echo "=================================================================="
echo "✅ Colab GPU Orchestrator запущен в Docker!"
echo "🌐 Веб-панель управления: http://${LAN_IP}:${PORT}"
echo ""
echo "ОСТАЛОСЬ 2 ШАГА:"
echo "1. Один раз авторизуйте Google-аккаунт внутри контейнера (токены сохранятся в volume):"
echo "     docker compose exec -it colab-gpu colab usage"
echo ""
echo "2. На роутере с белым IP добавьте правило PAT (Port Forwarding):"
echo "     Внешний TCP порт 2222  --->  ${LAN_IP}:22"
echo "   Если включён ufw:"
echo "     sudo ufw allow 22/tcp"
echo "     sudo ufw allow from 192.168.0.0/16 to any port ${PORT},11434,8188,8190,8195 proto tcp"
echo "   Затем укажите ваш белый IP во вкладке «Сеть (Router PAT / SSH)» веб-панели."
echo "=================================================================="
