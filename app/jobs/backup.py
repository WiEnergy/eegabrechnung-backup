"""Backup-Lauf: EEG-Exporte, Datenbank, Volumes, Konfiguration -> lokal + Ziele."""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import retention
from ..api_client import EegApi, sha256
from ..config import ALL_SECTIONS, DATA_DIR, AppConfig
from ..hostops import HostOps, same_filesystem_warning
from ..remote import api_endpoint
from ..state import Run
from ..targets import Target
from . import slug

BACKUP_DIR = DATA_DIR / "backups"


def _fmt(n: float) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def run_backup(cfg: AppConfig, trigger: str = "manual") -> Run:
    bc = cfg.backup
    inst = cfg.instances[bc.source]
    run = Run("backup", trigger)
    name = datetime.now(timezone.utc).strftime(retention.FMT)
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    work = BACKUP_DIR / f".{name}.partial"
    work.mkdir()
    manifest: dict = {"name": name, "source": bc.source, "source_label": inst.label,
                      "started_at": datetime.now(timezone.utc).isoformat(), "items": []}
    t0 = time.time()
    run.info(f"Backup {name} von Instanz '{bc.source}' gestartet")
    fs_warn = same_filesystem_warning(inst)
    if fs_warn:
        run.warn(fs_warn)

    def add(kind: str, path: Path, **extra):
        item = {"kind": kind, "file": str(path.relative_to(work)), "bytes": path.stat().st_size,
                "sha256": sha256(path), **extra}
        manifest["items"].append(item)
        return item

    # 1) EEG-Exporte über die API
    if bc.eeg_export.enabled:
        try:
            with api_endpoint(inst) as url, EegApi(url, inst.api) as api:
                eegs = [e for e in api.list_eegs() if bc.eegs.matches(str(e["id"]), e.get("name", ""))]
                run.info(f"{len(eegs)} EEG(s) werden exportiert")
                for e in eegs:
                    dest = work / "eeg" / f"{slug(e['name'])}__{e['id']}.json.gz"
                    try:
                        t = time.time()
                        info = api.export(str(e["id"]), dest)
                        c = info["counts"]
                        add("eeg_export", dest, eeg_id=str(e["id"]), eeg_name=e["name"],
                            gemeinschaft_id=e.get("gemeinschaft_id"),
                            counts={k: v for k, v in c.items() if k != "_meta"})
                        run.info(
                            f"EEG '{e['name']}': {c['members']} Mitglieder, {c['meter_points']} Zählpunkte, "
                            f"{c['invoices']} Rechnungen, {c['readings']} Messwerte – "
                            f"{_fmt(info['bytes'])} ({_fmt(info['gz_bytes'])} komprimiert) in {time.time()-t:.0f}s")
                    except Exception as ex:
                        run.error(f"Export EEG '{e.get('name')}' fehlgeschlagen: {ex}")
        except Exception as ex:
            run.error(f"EEG-Export nicht möglich: {ex}")

    # 2) Host-Sicherungen (DB, Volumes, Konfiguration)
    need_host = bc.database.enabled or bc.files.enabled or bc.app_config.enabled
    if need_host and inst.host_access == "none":
        run.warn("Datenbank-/Datei-/Konfigurationsbackup übersprungen: host_access ist 'none'")
    elif need_host:
        try:
            ops = HostOps(inst)
            disc = ops.discover()
            manifest["app_version"] = ops.app_version()
            manifest["compose"] = disc
            run.info(f"eegabrechnung gefunden: {disc['dir']} (Projekt {disc['project']}, "
                     f"Datenbank {disc['postgres']}), Version {manifest['app_version']}")
            if bc.database.enabled:
                try:
                    stats = ops.database_stats()
                    dest = work / "database" / "eegabrechnung.dump"
                    ops.dump_database(dest)
                    add("database", dest, format="pg_dump custom", stats=stats)
                    manifest["schema_version"] = stats.get("schema_version")
                    run.info(f"Datenbank gesichert: {_fmt(dest.stat().st_size)} "
                             f"(Schema {stats.get('schema_version', '?')}, {stats.get('eegs', '?')} EEGs, "
                             f"{stats.get('energy_readings', '?')} Messwerte)")
                except Exception as ex:
                    run.error(f"Datenbank-Backup fehlgeschlagen: {ex}")
            if bc.files.enabled:
                try:
                    vols = ops.volumes()
                    if not vols:
                        run.warn("keine Docker-Volumes gefunden")
                    for v in vols:
                        dest = work / "files" / f"{ops.archive_name(v)}.tar.gz"
                        try:
                            ops.archive_volume(v, dest)
                            add("volume", dest, volume=v)
                            run.info(f"Volume {v}: {_fmt(dest.stat().st_size)}")
                        except Exception as ex:
                            run.error(f"Volume {v} fehlgeschlagen: {ex}")
                except Exception as ex:
                    run.error(f"Volume-Backup fehlgeschlagen: {ex}")
            if bc.app_config.enabled:
                try:
                    dest = work / "config" / "app-config.tar.gz"
                    ops.archive_config(dest)
                    add("app_config", dest, dir=ops.compose_dir)
                    run.info(f"Konfiguration (.env, Compose, Caddy) gesichert: {_fmt(dest.stat().st_size)}")
                except Exception as ex:
                    run.error(f"Konfigurationsbackup fehlgeschlagen: {ex}")
        except Exception as ex:
            run.error(f"Host-Zugriff fehlgeschlagen: {ex}")

    # 3) abschließen
    manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
    manifest["status"] = run.status
    manifest["errors"] = run.errors
    (work / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    final = BACKUP_DIR / name
    if not manifest["items"]:
        shutil.rmtree(work, ignore_errors=True)
        run.error("Backup leer – nichts gesichert")
        final = None
    else:
        work.rename(final)
        total = sum(i["bytes"] for i in manifest["items"])
        run.info(f"lokal gespeichert: {len(manifest['items'])} Dateien, {_fmt(total)}")

    # 4) Ziele
    upload_ok: dict[str, str] = {}
    if final is not None:
        for tc in bc.targets:
            if not tc.enabled:
                continue
            if run.errors:
                run.warn(f"Ziel {tc.name}: nicht hochgeladen, weil das Backup Fehler enthält")
                continue
            try:
                t = time.time()
                tgt = Target(tc)
                tgt.upload(final)
                upload_ok[tc.name] = "ok"
                run.info(f"Ziel {tc.name} ({tc.type}): hochgeladen und geprüft in {time.time()-t:.0f}s")
                deleted = _prune_target(tgt, tc.retention or bc.retention)
                if deleted:
                    run.info(f"Ziel {tc.name}: {len(deleted)} alte Sicherung(en) entfernt")
            except Exception as ex:
                upload_ok[tc.name] = "failed"
                run.error(f"Ziel {tc.name} fehlgeschlagen: {ex}")

    # 5) lokale Aufbewahrung
    try:
        deleted = prune_local(bc.retention)
        if deleted:
            run.info(f"lokal {len(deleted)} alte Sicherung(en) entfernt")
    except Exception as ex:
        run.warn(f"lokale Aufbewahrung: {ex}")

    run.summary = {
        "name": name if final else None,
        "eegs": sum(1 for i in manifest["items"] if i["kind"] == "eeg_export"),
        "bytes": sum(i["bytes"] for i in manifest["items"]),
        "targets": upload_ok,
        "duration_s": round(time.time() - t0),
    }
    st = run.finish()
    run.info(f"Backup beendet: {st}")
    return run


def _prune_target(tgt: Target, ret) -> list[str]:
    names = tgt.list_runs()
    victims = retention.select_delete(names, ret)
    for n in victims:
        tgt.delete_run(n)
    return victims


def read_manifest(d: Path) -> dict:
    try:
        return json.loads((d / "manifest.json").read_text())
    except Exception:
        return {}


def list_local() -> list[dict]:
    if not BACKUP_DIR.exists():
        return []
    out = []
    for d in sorted(BACKUP_DIR.iterdir(), reverse=True):
        if d.is_dir() and retention.parse(d.name):
            m = read_manifest(d)
            out.append({"name": d.name, "status": m.get("status", "?"),
                        "items": m.get("items", []), "app_version": m.get("app_version"),
                        "schema_version": m.get("schema_version"),
                        "bytes": sum(i.get("bytes", 0) for i in m.get("items", []))})
    return out


def prune_local(ret) -> list[str]:
    """Fehlerhafte Sicherungen zählen nicht für die Aufbewahrung und werden nach
    7 Tagen gelöscht; die übrigen nach GFS."""
    dirs = [d for d in BACKUP_DIR.iterdir() if d.is_dir() and retention.parse(d.name)]
    good = [d.name for d in dirs if read_manifest(d).get("status") in ("ok", "warning")]
    victims = set(retention.select_delete(good, ret))
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
    for d in dirs:
        if d.name not in good and retention.parse(d.name) < cutoff:
            victims.add(d.name)
    # verwaiste Teil-Verzeichnisse abgebrochener Läufe
    for d in BACKUP_DIR.glob(".*.partial"):
        if time.time() - d.stat().st_mtime > 86400:
            shutil.rmtree(d, ignore_errors=True)
    for n in sorted(victims):
        shutil.rmtree(BACKUP_DIR / n, ignore_errors=True)
    return sorted(victims)


def find_export(backup_name: str, eeg_id: str) -> Path | None:
    d = BACKUP_DIR / backup_name
    for p in (d / "eeg").glob(f"*__{eeg_id}.json.gz"):
        return p
    return None


__all__ = ["run_backup", "list_local", "prune_local", "find_export", "BACKUP_DIR", "ALL_SECTIONS"]
