"""SSH-Schlüssel, Befehlsausführung (lokal oder per SSH) und SSH-Tunnel."""
from __future__ import annotations

import os
import shlex
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Iterator, Optional

from .config import DATA_DIR, InstanceConfig, SshConfig

SSH_DIR = DATA_DIR / "ssh"
DEFAULT_KEY = SSH_DIR / "id_ed25519"


class RemoteError(RuntimeError):
    pass


def ensure_key() -> Path:
    """Erzeugt beim ersten Start ein Schlüsselpaar für die Appliance."""
    SSH_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SSH_DIR, 0o700)
    if not DEFAULT_KEY.exists():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "eegabrechnung-backup",
             "-f", str(DEFAULT_KEY)],
            check=True,
        )
    return DEFAULT_KEY


def public_key() -> str:
    try:
        ensure_key()
        return DEFAULT_KEY.with_suffix(".pub").read_text().strip()
    except Exception as e:  # ssh-keygen fehlt (z. B. in Tests)
        return f"(kein Schlüssel: {e})"


def ssh_base(ssh: SshConfig) -> list[str]:
    key = ssh.key_file or str(DEFAULT_KEY)
    return [
        "ssh", "-i", key, "-p", str(ssh.port),
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={SSH_DIR / 'known_hosts'}",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=6",
        "-o", "ConnectTimeout=20",
    ]


class Executor:
    """Führt Shell-Befehle auf dem Host einer eegabrechnung-Instanz aus."""

    def __init__(self, inst: InstanceConfig):
        if inst.host_access == "none":
            raise RemoteError("für diese Instanz ist kein Host-Zugriff konfiguriert (host_access: none)")
        self.inst = inst
        self.mode = inst.host_access

    def _argv(self, cmd: str) -> list[str]:
        if self.mode == "local":
            return ["sh", "-c", cmd]
        ssh = self.inst.ssh
        assert ssh is not None
        return ssh_base(ssh) + [f"{ssh.user}@{ssh.host}", "--", cmd]

    def run(self, cmd: str, timeout: int = 300, check: bool = True) -> str:
        p = subprocess.run(self._argv(cmd), capture_output=True, text=True, timeout=timeout)
        if check and p.returncode != 0:
            raise RemoteError(f"Befehl fehlgeschlagen ({p.returncode}): {cmd}\n{p.stderr.strip()[-2000:]}")
        return p.stdout

    def run_to_file(self, cmd: str, dest: Path, timeout: int = 6 * 3600) -> int:
        """Leitet stdout eines Befehls in eine Datei; gibt die Byte-Anzahl zurück."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        with open(tmp, "wb") as out:
            p = subprocess.run(self._argv(cmd), stdout=out, stderr=subprocess.PIPE, timeout=timeout)
        if p.returncode != 0:
            tmp.unlink(missing_ok=True)
            raise RemoteError(
                f"Befehl fehlgeschlagen ({p.returncode}): {cmd}\n"
                f"{p.stderr.decode(errors='replace').strip()[-2000:]}")
        tmp.replace(dest)
        return dest.stat().st_size

    def run_from_file(self, cmd: str, src: Path, timeout: int = 6 * 3600) -> str:
        with open(src, "rb") as inp:
            p = subprocess.run(self._argv(cmd), stdin=inp, capture_output=True, timeout=timeout)
        if p.returncode != 0:
            raise RemoteError(
                f"Befehl fehlgeschlagen ({p.returncode}): {cmd}\n"
                f"{p.stderr.decode(errors='replace').strip()[-2000:]}")
        return p.stdout.decode(errors="replace")


def q(s: str) -> str:
    return shlex.quote(s)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def api_endpoint(inst: InstanceConfig) -> Iterator[str]:
    """Liefert die Basis-URL der API; baut bei Bedarf einen SSH-Tunnel auf."""
    if not inst.tunnel:
        yield inst.api.url
        return
    assert inst.ssh is not None
    host, port = inst.api_target()
    local = _free_port()
    argv = ssh_base(inst.ssh) + [
        "-N", "-o", "ExitOnForwardFailure=yes",
        "-L", f"127.0.0.1:{local}:{host}:{port}",
        f"{inst.ssh.user}@{inst.ssh.host}",
    ]
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.time() + 30
        while True:
            if proc.poll() is not None:
                err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
                raise RemoteError(f"SSH-Tunnel zu {inst.ssh.host} fehlgeschlagen: {err.strip()}")
            try:
                with socket.create_connection(("127.0.0.1", local), timeout=1):
                    break
            except OSError:
                if time.time() > deadline:
                    raise RemoteError(f"SSH-Tunnel zu {inst.ssh.host}: Zeitüberschreitung")
                time.sleep(0.3)
        scheme = "https" if inst.api.url.startswith("https") else "http"
        yield f"{scheme}://127.0.0.1:{local}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
