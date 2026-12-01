"""Externe Backup-Ziele (lokal, SFTP, SMB/NAS, S3) über rclone."""
from __future__ import annotations

import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import TargetConfig
from .remote import DEFAULT_KEY

RCLONE = os.environ.get("RCLONE_BIN", "rclone")


class TargetError(RuntimeError):
    pass


def obscure(pw: str) -> str:
    p = subprocess.run([RCLONE, "obscure", "-"], input=pw, capture_output=True, text=True)
    if p.returncode != 0:
        raise TargetError(f"rclone obscure fehlgeschlagen: {p.stderr.strip()}")
    return p.stdout.strip()


def section(name: str, opts: dict) -> str:
    lines = [f"[{name}]"] + [f"{k} = {v}" for k, v in opts.items() if v not in (None, "")]
    return "\n".join(lines) + "\n"


def build_rclone_config(t: TargetConfig) -> tuple[str, str]:
    """Gibt (Konfigurationstext, Remote-Basis) zurück."""
    from .config import env_name
    if t.type == "smb" and not t.password:
        raise TargetError(f"Passwort fehlt: {env_name('target', t.name, 'password')} in der .env eintragen")
    if t.type == "s3" and not t.secret_access_key:
        raise TargetError(f"Secret Key fehlt: {env_name('target', t.name, 'secret_key')} in der .env eintragen")
    if t.encrypt and not t.encrypt_password:
        raise TargetError("Verschlüsselung eingeschaltet, aber BACKUP_ENCRYPT_PASSWORD fehlt in der .env")
    base_name = f"t_{t.name}"
    path = t.path.strip("/")
    if t.type == "local":
        opts = {"type": "local"}
        base = "/" + path if not t.path.startswith("/") else t.path
    elif t.type == "sftp":
        opts = {"type": "sftp", "host": t.host, "user": t.user, "port": t.port or 22,
                "shell_type": "unix", "md5sum_command": "none", "sha1sum_command": "none"}
        if t.password:
            opts["pass"] = obscure(t.password)
        else:
            opts["key_file"] = t.key_file or str(DEFAULT_KEY)
        base = path
    elif t.type == "smb":
        opts = {"type": "smb", "host": t.host, "user": t.user, "port": t.port or 445,
                "domain": t.domain or ""}
        if t.password:
            opts["pass"] = obscure(t.password)
        base = f"{t.share}/{path}".rstrip("/")
    elif t.type == "s3":
        opts = {"type": "s3", "provider": t.provider, "env_auth": "false",
                "access_key_id": t.access_key_id, "secret_access_key": t.secret_access_key,
                "endpoint": t.endpoint or "", "region": t.region or "",
                "no_check_bucket": "true"}
        base = f"{t.bucket}/{path}".rstrip("/")
    else:  # pragma: no cover
        raise TargetError(f"unbekannter Zieltyp {t.type}")

    text = section(base_name, opts)
    remote = f"{base_name}:{base}"
    if t.encrypt and t.encrypt_password:
        copts = {"type": "crypt", "remote": remote,
                 "password": obscure(t.encrypt_password),
                 "filename_encryption": "standard", "directory_name_encryption": "false"}
        if t.encrypt_salt:
            copts["password2"] = obscure(t.encrypt_salt)
        text += "\n" + section(f"c_{t.name}", copts)
        remote = f"c_{t.name}:"
    return text, remote


class Target:
    def __init__(self, cfg: TargetConfig):
        self.cfg = cfg

    @contextmanager
    def _conf(self) -> Iterator[tuple[str, str]]:
        text, remote = build_rclone_config(self.cfg)
        fd, path = tempfile.mkstemp(prefix="rclone-", suffix=".conf")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text)
            os.chmod(path, 0o600)
            yield path, remote
        finally:
            os.unlink(path)

    def _rc(self, conf: str, *args: str, timeout: int = 6 * 3600) -> str:
        argv = [RCLONE, "--config", conf, "--retries", "3", "--low-level-retries", "10", *args]
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise TargetError(f"rclone {args[0]} ({self.cfg.name}): {p.stderr.strip()[-1500:]}")
        return p.stdout

    @staticmethod
    def _join(remote: str, sub: str) -> str:
        return remote + sub if remote.endswith(":") else f"{remote}/{sub}"

    def upload(self, run_dir: Path, sub: str = "") -> None:
        with self._conf() as (conf, remote):
            dest = self._join(self._join(remote, sub) if sub else remote, run_dir.name)
            self._rc(conf, "copy", str(run_dir), dest, "--transfers", "4")
            # Kontrolle: alles angekommen, Größen stimmen
            self._rc(conf, "check", str(run_dir), dest, "--one-way", "--size-only")

    def list_runs(self, sub: str = "") -> list[str]:
        with self._conf() as (conf, remote):
            try:
                out = self._rc(conf, "lsf", "--dirs-only", self._join(remote, sub) if sub else remote,
                               timeout=600)
            except TargetError as e:
                if "directory not found" in str(e).lower():
                    return []
                raise
        return sorted(line.rstrip("/") for line in out.splitlines() if line.strip())

    def delete_run(self, name: str, sub: str = "") -> None:
        with self._conf() as (conf, remote):
            base = self._join(remote, sub) if sub else remote
            self._rc(conf, "purge", self._join(base, name), timeout=3600)

    def test(self) -> str:
        with self._conf() as (conf, remote):
            self._rc(conf, "mkdir", remote, timeout=120)
            runs = self.list_runs()
        return f"erreichbar, {len(runs)} Sicherung(en) vorhanden"
