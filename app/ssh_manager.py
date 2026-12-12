from __future__ import annotations

import os
import stat
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from app.config import SSH_DIR


class SSHKeyManager:
    """Manages a dedicated Ed25519 SSH keypair restricted strictly to loopback reverse port forwarding."""

    def __init__(self, ssh_dir: Path = SSH_DIR) -> None:
        self.ssh_dir = ssh_dir
        self.private_key_path = self.ssh_dir / "colab_tunnel_ed25519"
        self.public_key_path = self.ssh_dir / "colab_tunnel_ed25519.pub"
        self.ensure_keypair()

    def ensure_keypair(self) -> None:
        self.ssh_dir.mkdir(parents=True, exist_ok=True)
        if self.private_key_path.exists() and self.public_key_path.exists():
            return

        private_key = ed25519.Ed25519PrivateKey.generate()
        priv_bytes = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.OpenSSH,
            encryption_algorithm=serialization.NoEncryption(),
        )
        pub_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.OpenSSH,
            format=serialization.PublicFormat.OpenSSH,
        )

        self.private_key_path.write_bytes(priv_bytes)
        try:
            os.chmod(self.private_key_path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass

        pub_line = pub_bytes.decode("ascii").strip() + " colab-gpu-orchestrator-tunnel\n"
        self.public_key_path.write_text(pub_line, encoding="utf-8")

    def rotate_keypair(self) -> dict[str, str]:
        if self.private_key_path.exists():
            self.private_key_path.unlink()
        if self.public_key_path.exists():
            self.public_key_path.unlink()
        self.ensure_keypair()
        return self.get_public_info()

    def get_private_key_pem(self) -> str:
        self.ensure_keypair()
        return self.private_key_path.read_text(encoding="utf-8")

    def get_public_key(self) -> str:
        self.ensure_keypair()
        return self.public_key_path.read_text(encoding="utf-8").strip()

    def get_restricted_authorized_keys_line(self) -> str:
        """
        Returns an OpenSSH authorized_keys entry locked down so the Colab VM
        can ONLY bind reverse ports on 127.0.0.1 of the Ubuntu mini-server
        (no shell, no PTY, no X11, no LAN pivot).
        """
        pub = self.get_public_key()
        return f'restrict,port-forwarding,permitlisten="127.0.0.1:*" {pub}'

    def get_public_info(self) -> dict[str, str]:
        return {
            "public_key": self.get_public_key(),
            "authorized_keys_entry": self.get_restricted_authorized_keys_line(),
            "private_key_path": str(self.private_key_path),
        }
