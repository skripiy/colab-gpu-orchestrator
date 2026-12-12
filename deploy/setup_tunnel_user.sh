#!/usr/bin/env bash
# Настройка изолированного SSH-пользователя `colabtunnel` на Ubuntu 24.04
# Разрешает ТОЛЬКО обратный проброс портов на 127.0.0.1 (без shell и доступа к файлам).
set -euo pipefail

TUNNEL_USER="${1:-colabtunnel}"
AUTH_KEY_LINE="${2:-}"

if [ "$(id -u)" -ne 0 ]; then
  echo "Запустите скрипт с правами root: sudo bash $0"
  exit 1
fi

if ! id -u "${TUNNEL_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/home/${TUNNEL_USER}" --shell /usr/sbin/nologin "${TUNNEL_USER}"
  # ВАЖНО для Ubuntu 24.04 (OpenSSH + UsePAM): используем '*', а не 'passwd -l' ('!'),
  # иначе sshd заблокирует вход даже по SSH-ключу!
  usermod -p '*' "${TUNNEL_USER}"
  echo "[+] Создан изолированный пользователь ${TUNNEL_USER} (/usr/sbin/nologin, вход только по ключу)"
else
  usermod -p '*' "${TUNNEL_USER}" >/dev/null 2>&1 || true
fi

SSH_DIR="/home/${TUNNEL_USER}/.ssh"
mkdir -p "${SSH_DIR}"
chmod 700 "${SSH_DIR}"

if [ -n "${AUTH_KEY_LINE}" ]; then
  echo "${AUTH_KEY_LINE}" > "${SSH_DIR}/authorized_keys"
  chmod 600 "${SSH_DIR}/authorized_keys"
  echo "[+] Ключ туннеля записан в ${SSH_DIR}/authorized_keys"
fi

chown -R "${TUNNEL_USER}:${TUNNEL_USER}" "${SSH_DIR}"

# Изолированное правило OpenSSH для пользователя туннеля в Ubuntu 24.04
cat <<EOF > /etc/ssh/sshd_config.d/90-colab-gpu-tunnel.conf
Match User ${TUNNEL_USER}
    PubkeyAuthentication yes
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    PermitTTY no
    X11Forwarding no
    AllowAgentForwarding no
    AllowTcpForwarding remote
    GatewayPorts no
EOF

sshd -t
# На Ubuntu 24.04 служба называется ssh.service
systemctl reload ssh || systemctl restart ssh
echo "[+] OpenSSH перезагружен, Reverse-SSH туннель для ${TUNNEL_USER} готов."
