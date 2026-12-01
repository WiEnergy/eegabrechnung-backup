"""Website-Sicherung: Webspace per FTP/FTPS/SFTP spiegeln, Stände mit Hardlinks
platzsparend aufheben, einzelne Dateien, Verzeichnisse oder alles zurückspielen.

Aufbau unter DATA_DIR/websites/<site>/:
    2026-12-01T024500Z/        Abbild des Webspace zu diesem Zeitpunkt
    2026-12-01T024500Z.json    Metadaten (Dateien, Größe, Änderungen)
Unveränderte Dateien sind Hardlinks auf den vorherigen Stand und belegen keinen
zusätzlichen Platz.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterator, Optional

from .. import retention
from ..config import DATA_DIR, AppConfig, WebsiteConfig
from ..remote import DEFAULT_KEY
from ..state import Run
from ..targets import RCLONE, Target, obscure, section

SITES_DIR = DATA_DIR / "websites"


class WebsiteError(RuntimeError):
    pass


# ------------------------------------------------------------------ rclone

def site_rclone_config(s: WebsiteConfig) -> tuple[str, str]:
    from ..config import env_name
    if s.protocol != "sftp" and not s.password:
        raise WebsiteError(f"Passwort fehlt: {env_name('website', s.name, 'password')} in der .env eintragen")
    root = s.path if s.path.startswith("/") else "/" + s.path
    if s.protocol == "sftp":
        opts = {"type": "sftp", "host": s.host, "user": s.user, "port": s.port or 22,
                "shell_type": "unix", "md5sum_command": "none", "sha1sum_command": "none"}
        if s.password:
            opts["pass"] = obscure(s.password)
        else:
            opts["key_file"] = s.key_file or str(DEFAULT_KEY)
    else:
        opts = {"type": "ftp", "host": s.host, "user": s.user,
                "port": s.port or (990 if s.protocol == "ftps-implicit" else 21),
                "pass": obscure(s.password or ""),
                "tls": "true" if s.protocol == "ftps-implicit" else "false",
                "explicit_tls": "true" if s.protocol == "ftps" else "false",
                "no_check_certificate": "true" if s.insecure_tls else "false",
                "concurrency": "4"}
    return section(f"w_{s.name}", opts), f"w_{s.name}:{root}"


@contextmanager
def _conf(s: WebsiteConfig) -> Iterator[tuple[str, str]]:
    text, remote = site_rclone_config(s)
    fd, path = tempfile.mkstemp(prefix="rclone-site-", suffix=".conf")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(path, 0o600)
        yield path, remote
    finally:
        os.unlink(path)


def _rclone(conf: str, *args: str, timeout: int = 4 * 3600) -> subprocess.CompletedProcess:
    argv = [RCLONE, "--config", conf, "--retries", "3", "--low-level-retries", "10", *args]
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


_CHANGE_RE = re.compile(r"(?:INFO|NOTICE)\s*:\s*(.+?):\s*(Copied \(new\)|Copied \(replaced existing\)|Deleted|"
                        r"Skipped copy as --dry-run is set.*|Skipped delete as --dry-run is set.*|"
                        r"Skipped update modification time.*)")


def _changes(log: str) -> list[tuple[str, str]]:
    out = []
    for line in log.splitlines():
        m = _CHANGE_RE.search(line)
        if m:
            what = m.group(2)
            if what.startswith("Skipped copy"):
                what = "würde kopieren"
            elif what.startswith("Skipped delete"):
                what = "würde löschen"
            elif what.startswith("Skipped update"):
                continue
            out.append((m.group(1).strip(), what))
    return out


_rclone_inplace_safe: Optional[bool] = None


def rclone_writes_atomically() -> bool:
    """Ab rclone 1.63 werden Dateien über eine Temporärdatei + Umbenennen geschrieben.
    Nur dann ist es sicher, einen neuen Stand aus Hardlinks des alten aufzubauen."""
    global _rclone_inplace_safe
    if _rclone_inplace_safe is None:
        try:
            out = subprocess.run([RCLONE, "version"], capture_output=True, text=True, timeout=20).stdout
            m = re.search(r"v(\d+)\.(\d+)", out)
            _rclone_inplace_safe = bool(m and (int(m.group(1)), int(m.group(2))) >= (1, 63))
        except Exception:
            _rclone_inplace_safe = False
    return _rclone_inplace_safe


def probe_site(s: WebsiteConfig) -> str:
    with _conf(s) as (conf, remote):
        p = _rclone(conf, "lsf", "--max-depth", "1", remote, timeout=120)
    if p.returncode != 0:
        raise WebsiteError(p.stderr.strip()[-800:])
    names = [x for x in p.stdout.splitlines() if x.strip()]
    return f"verbunden, {len(names)} Einträge im Wurzelverzeichnis: " + ", ".join(names[:15])


# ------------------------------------------------------------------ Stände

def _hardlink_tree(src: Path, dst: Path):
    for root, dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        (dst / rel).mkdir(parents=True, exist_ok=True)
        for f in files:
            os.link(Path(root) / f, dst / rel / f)


def _tree_stats(d: Path) -> tuple[int, int]:
    n = b = 0
    for root, _, files in os.walk(d):
        for f in files:
            n += 1
            b += (Path(root) / f).stat().st_size
    return n, b


def list_snapshots(site: str) -> list[dict]:
    base = SITES_DIR / site
    if not base.exists():
        return []
    out = []
    for d in sorted(base.iterdir(), reverse=True):
        if d.is_dir() and retention.parse(d.name):
            meta = {}
            try:
                meta = json.loads((base / f"{d.name}.json").read_text())
            except Exception:
                pass
            out.append({"name": d.name, **meta})
    return out


def snapshot_dir(site: str, snap: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", site) or not retention.parse(snap):
        raise WebsiteError("ungültige Website oder ungültiger Stand")
    d = SITES_DIR / site / snap
    if not d.is_dir():
        raise WebsiteError(f"Stand {snap} von '{site}' nicht vorhanden")
    return d


def safe_rel(path: str) -> str:
    """Normalisiert einen relativen Pfad innerhalb eines Stands ('' = Wurzel)."""
    p = PurePosixPath("/" + (path or "").strip()).as_posix()
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if ".." in parts:
        raise WebsiteError("ungültiger Pfad")
    return "/".join(parts)


def _prune_local(site: str, ret) -> list[str]:
    base = SITES_DIR / site
    names = [d.name for d in base.iterdir() if d.is_dir() and retention.parse(d.name)]
    victims = retention.select_delete(names, ret)
    for n in victims:
        shutil.rmtree(base / n, ignore_errors=True)
        (base / f"{n}.json").unlink(missing_ok=True)
    for d in base.glob(".*.partial"):
        shutil.rmtree(d, ignore_errors=True)
    return victims


def backup_site(cfg: AppConfig, s: WebsiteConfig, run: Run) -> Optional[str]:
    base = SITES_DIR / s.name
    base.mkdir(parents=True, exist_ok=True)
    name = datetime.now(timezone.utc).strftime(retention.FMT)
    work = base / f".{name}.partial"
    shutil.rmtree(work, ignore_errors=True)
    snaps = list_snapshots(s.name)
    prev = base / snaps[0]["name"] if snaps else None
    prev_files = snaps[0].get("files", 0) if snaps else 0
    t = time.time()
    try:
        if prev and rclone_writes_atomically():
            _hardlink_tree(prev, work)
        else:
            work.mkdir()
        with _conf(s) as (conf, remote):
            args = ["sync", remote, str(work), "--log-level", "INFO", "--transfers", "4",
                    "--create-empty-src-dirs"]
            for pat in s.exclude:
                args += ["--exclude", pat]
            p = _rclone(conf, *args)
        if p.returncode != 0:
            raise WebsiteError(p.stderr.strip()[-1500:] or f"rclone Fehlercode {p.returncode}")
        changes = _changes(p.stderr)
        files, size = _tree_stats(work)
        if files == 0:
            raise WebsiteError("keine Dateien gefunden – Pfad, Benutzer oder Ausschlüsse prüfen")
        if prev_files and files < prev_files * s.min_file_ratio:
            raise WebsiteError(
                f"nur {files} Dateien statt bisher {prev_files} – Stand wird nicht übernommen "
                "(Website beschädigt/geleert oder falscher Pfad?). Bei Absicht min_file_ratio senken.")
        work.rename(base / name)
        meta = {"files": files, "bytes": size, "seconds": round(time.time() - t),
                "new": sum(1 for _, w in changes if w == "Copied (new)"),
                "changed": sum(1 for _, w in changes if w == "Copied (replaced existing)"),
                "deleted": sum(1 for _, w in changes if w == "Deleted"),
                "host": s.host, "path": s.path, "protocol": s.protocol,
                "changes_sample": [f"{w}: {f}" for f, w in changes[:200]]}
        (base / f"{name}.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False))
        run.info(f"Website '{s.label or s.name}': {files} Dateien, {size/1048576:.1f} MB – "
                 f"{meta['new']} neu, {meta['changed']} geändert, {meta['deleted']} gelöscht "
                 f"seit letztem Stand ({meta['seconds']}s)")
        return name
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise


def run_website_backup(cfg: AppConfig, trigger: str = "manual", only: Optional[str] = None) -> Run:
    wc = cfg.websites
    run = Run("website", trigger)
    sites = [s for s in wc.sites if s.enabled and (only is None or s.name == only)]
    run.info(f"Website-Sicherung gestartet: {', '.join(s.name for s in sites) or 'keine Website konfiguriert'}")
    results: dict[str, str] = {}
    for s in sites:
        try:
            snap = backup_site(cfg, s, run)
            results[s.name] = "ok"
            if wc.upload_to_targets:
                for tc in cfg.backup.targets:
                    if not tc.enabled:
                        continue
                    sub = f"websites/{s.name}"
                    try:
                        tgt = Target(tc)
                        tgt.upload(SITES_DIR / s.name / snap, sub)
                        victims = retention.select_delete(tgt.list_runs(sub), tc.retention or wc.retention)
                        for v in victims:
                            tgt.delete_run(v, sub)
                        run.info(f"Website '{s.name}' → Ziel {tc.name}: hochgeladen"
                                 + (f", {len(victims)} alte Stände entfernt" if victims else ""))
                    except Exception as ex:
                        run.error(f"Website '{s.name}' → Ziel {tc.name}: {ex}")
            deleted = _prune_local(s.name, wc.retention)
            if deleted:
                run.info(f"Website '{s.name}': {len(deleted)} alte Stände lokal entfernt")
        except Exception as ex:
            results[s.name] = "failed"
            run.error(f"Website '{s.label or s.name}' fehlgeschlagen: {ex}")
    run.summary = {"sites": results}
    st = run.finish()
    run.info(f"Website-Sicherung beendet: {st}")
    return run


# ------------------------------------------------------------------ Wiederherstellen

def run_website_restore(cfg: AppConfig, site: str, snap: str, path: str, target_site: str,
                        mode: str = "copy", dry_run: bool = True, trigger: str = "manual") -> Run:
    """Spielt eine Datei, ein Verzeichnis oder den ganzen Stand zurück.

    mode=copy   überträgt fehlende und abweichende Dateien, löscht nichts auf dem Server
    mode=sync   spiegelt den Stand exakt (Dateien, die es im Stand nicht gibt, werden gelöscht)
    """
    run = Run("website-restore", trigger)
    try:
        if mode not in ("copy", "sync"):
            raise WebsiteError("ungültiger Modus")
        src_root = snapshot_dir(site, snap)
        rel = safe_rel(path)
        src = src_root / rel if rel else src_root
        if not src.exists():
            raise WebsiteError(f"'{rel}' gibt es im Stand {snap} nicht")
        tgt = cfg.websites.get(target_site)
        what = f"Datei '{rel}'" if src.is_file() else (f"Verzeichnis '{rel}'" if rel else "gesamte Website")
        run.info(f"{'VORSCHAU – ' if dry_run else ''}{what} aus Stand {snap} von '{site}' → "
                 f"'{target_site}' ({tgt.protocol}://{tgt.host}{tgt.path}), Modus: "
                 f"{'spiegeln (mit Löschen)' if mode == 'sync' else 'zurückkopieren (ohne Löschen)'}")
        if src.is_file() and mode == "sync":
            mode = "copy"
        with _conf(tgt) as (conf, remote):
            if src.is_file():
                parent = str(PurePosixPath(rel).parent)
                dest = remote.rstrip("/") + ("/" + parent if parent != "." else "")
                args = ["copy", str(src), dest]
            else:
                dest = remote.rstrip("/") + ("/" + rel if rel else "")
                args = [mode, str(src), dest, "--create-empty-src-dirs"]
                # Ausschlüsse gelten auch beim Spiegeln: sonst würden z. B. Cache-Verzeichnisse gelöscht
                for pat in tgt.exclude:
                    args += ["--exclude", pat]
            args += ["--log-level", "INFO", "--transfers", "4"]
            if dry_run:
                args.append("--dry-run")
            p = _rclone(conf, *args)
        changes = _changes(p.stderr)
        if p.returncode != 0:
            raise WebsiteError(p.stderr.strip()[-1500:])
        for f, w in changes[:500]:
            run.info(f"{w}: {f}")
        if len(changes) > 500:
            run.info(f"… und {len(changes) - 500} weitere")
        if not changes:
            run.info("keine Unterschiede – auf dem Server ist bereits dieser Stand")
        run.info(f"{'Vorschau' if dry_run else 'Wiederherstellung'} abgeschlossen: {len(changes)} Änderung(en)")
        run.summary = {"site": site, "snapshot": snap, "path": rel, "target": target_site,
                       "mode": mode, "dry_run": dry_run, "changes": len(changes)}
    except Exception as ex:
        run.error(f"Website-Wiederherstellung fehlgeschlagen: {ex}")
    run.finish()
    return run


def zip_path(site: str, snap: str, path: str) -> Path:
    """Packt ein Verzeichnis eines Stands als ZIP (für den Download)."""
    rel = safe_rel(path)
    src = snapshot_dir(site, snap) / rel if rel else snapshot_dir(site, snap)
    if not src.is_dir():
        raise WebsiteError("kein Verzeichnis")
    tmp = DATA_DIR / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    stem = f"{site}_{snap}" + (f"_{rel.replace('/', '_')}" if rel else "")
    out = Path(shutil.make_archive(str(tmp / stem), "zip", root_dir=src))
    return out
