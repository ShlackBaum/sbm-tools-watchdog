"""Ограниченный канал управления prod. Входящие данные никогда не становятся командами."""
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import tempfile

# Отдельное имя для ключа управления на порту 22. Никакого доверия при первом входе.
HOST_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAUr/xsEoE3QzjALQ29IGhTEGy33nJu0/NITlONQ7dx/"
UNKNOWN = "UNKNOWN"


def as_status(output):
    """Любое расхождение с двумя строками status запрещает автоматическое действие."""
    states = {}
    for line in output.splitlines():
        entry = re.fullmatch(r"prahov-(prod|pilot)[ \t]+([A-Z]+)", line.strip())
        if not entry or entry[1] in states:
            return UNKNOWN
        states[entry[1]] = entry[2]
    if set(states) != {"prod", "pilot"} or states["prod"] not in ("RUNNING", "STOPPED"):
        return UNKNOWN
    return states["prod"]


def connect(secret, host, command):
    if command not in ("status", "restart prod"):
        raise ValueError("unsupported operation")
    if command == "restart prod" and os.environ.get("DRY_RUN") != "0":
        return None
    if not secret or not host:
        return None
    try:
        address = ipaddress.IPv4Address(host)
        with tempfile.TemporaryDirectory(prefix="wd-") as folder:
            key = Path(folder) / "identity"
            hosts = Path(folder) / "hosts"
            hosts.write_text(f"wd-control {HOST_KEY}\n", encoding="ascii")
            with key.open("xb") as stream:
                key.chmod(0o600)
                stream.write(secret.replace("\r", "").strip().encode("ascii") + b"\n")
            response = subprocess.run([
                "ssh", "-F", "none", "-T", "-n", "-p", "22", "-i", str(key),
                "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none",
                "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=ssh-ed25519",
                "-o", "HostKeyAlias=wd-control", "-o", "GlobalKnownHostsFile=none",
                "-o", f'UserKnownHostsFile="{hosts.as_posix()}"',
                "-o", "ConnectTimeout=10", f"prahov-ctl@{address}", command,
            ], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45,
                env={k: os.environ[k] for k in (
                    "PATH", "SystemRoot", "USERPROFILE", "PROGRAMDATA", "WINDIR", "TEMP", "TMP"
                ) if k in os.environ})
            if response.returncode == 0:
                return response.stdout.decode("ascii", errors="replace")
    except (ValueError, OSError, subprocess.TimeoutExpired):
        pass
    return None


class ProdControl:
    def __init__(self):
        self._secret = os.environ.pop("PRAHOV_CTL_KEY", "")
        self._host = os.environ.get("PRAHOV_CTL_HOST", "")

    def status(self):
        return as_status(connect(self._secret, self._host, "status") or "")

    def restart(self):
        reply = connect(self._secret, self._host, "restart prod")
        return reply is not None and "not allowed" not in reply.lower()
