"""Wiederherstellung von Datenbank, Daten-Verzeichnissen, Konfiguration und weiteren
Containern aus einer lokalen Sicherung. Vor jedem Schritt wird der aktuelle Stand
gesichert (DATA_DIR/vor-restore/…); vorhandene Datenbanken werden nicht überschrieben,
sondern umbenannt und bleiben erhalten."""
from __future__ import annotations

import json
import tarfile
from datetime import datetime
from pathlib import Path

from ..config import DATA_DIR, AppConfig
from ..hostops import HostOps
from ..state import Run
from . import slug
from .backup import BACKUP_DIR, read_manifest

SAFETY_DIR = DATA_DIR / "vor-restore"

EEG_KINDS = ("app_config", "volume", "database")
EXTRA_KINDS = ("extra_config", "extra_volume", "extra_database")
ORDER = {"app_config": 0, "extra_config": 0, "extra_database": 1, "database": 1, "volume": 2, "extra_volume": 2}
LABELS = {"database": "Datenbank", "volume": "Daten", "app_config": "Konfiguration (.env, Compose)",
          "extra_database": "Datenbank", "extra_volume": "Daten", "extra_config": "Compose-Konfiguration",
          "extra_inspect": "Container-Beschreibung"}
RESTORABLE = EEG_KINDS + EXTRA_KINDS


def _fmt(n: int) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def list_safety() -> list[dict]:
    """Sicherheitskopien, die vor Wiederherstellungen angelegt wurden."""
    if not SAFETY_DIR.exists():
        return []
    out = []
    for d in sorted(SAFETY_DIR.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        try:
            info = json.loads((d / "info.json").read_text())
        except Exception:
            info = {}
        files = [{"file": str(f.relative_to(d)), "bytes": f.stat().st_size}
                 for f in sorted(d.rglob("*")) if f.is_file() and f.name != "info.json"]
        out.append({"name": d.name, "files": files, **info})
    return out


def run_host_restore(cfg: AppConfig, backup_name: str, files: list[str], instance: str,
                     trigger: str = "manual") -> Run:
    run = Run("host-restore", trigger)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    base = BACKUP_DIR / backup_name
    safety = SAFETY_DIR / f"{stamp}_{slug(instance)}"
    restarted: list[str] = []
    try:
        man = read_manifest(base)
        items = [i for i in man.get("items", []) if i.get("file") in files and i.get("kind") in RESTORABLE]
        if not items:
            raise RuntimeError("nichts Wiederherstellbares ausgewählt")
        inst = cfg.instances[instance]
        ops = HostOps(inst)
        safety.mkdir(parents=True, exist_ok=True)
        (safety / "info.json").write_text(json.dumps({
            "backup": backup_name, "instance": instance, "run": run.id,
            "items": [i["file"] for i in items]}, ensure_ascii=False))
        run.info(f"Wiederherstellung aus Sicherung {backup_name} nach '{inst.label or instance}' – "
                 f"aktueller Stand wird vorher nach vor-restore/{safety.name} gesichert")

        eeg = sorted([i for i in items if i["kind"] in EEG_KINDS], key=lambda i: ORDER[i["kind"]])
        extra: dict[str, list] = {}
        for i in items:
            if i["kind"] in EXTRA_KINDS:
                extra.setdefault(i["container"], []).append(i)

        if eeg:
            ops.discover()
            stopped: list[str] = []
            try:
                for it in eeg:
                    src = base / it["file"]
                    if it["kind"] in ("database", "volume") and not stopped:
                        stopped = ops.running_project_containers(keep_postgres=True)
                        if stopped:
                            run.info("eegabrechnung angehalten: " + ", ".join(stopped))
                            ops.stop(stopped)
                    _restore_item(ops, run, it, src, safety, stamp)
            finally:
                if stopped:
                    ops.start(stopped)
                    restarted += stopped
                    run.info("eegabrechnung wieder gestartet")

        for cname, its in extra.items():
            its.sort(key=lambda i: ORDER[i["kind"]])
            state = ops.container_state(cname)
            stopped_c = False
            try:
                for it in its:
                    src = base / it["file"]
                    if it["kind"] == "extra_database" and state != "running":
                        run.error(f"Container {cname}: Datenbank nicht eingespielt – der Container läuft nicht "
                                  f"(zuerst Konfiguration wiederherstellen und mit 'docker compose up -d' starten)")
                        continue
                    if it["kind"] == "extra_volume" and state == "running" and not stopped_c:
                        run.info(f"Container {cname} angehalten")
                        ops.stop([cname])
                        stopped_c = True
                    _restore_item(ops, run, it, src, safety, stamp, prefix=f"Container {cname}: ")
            finally:
                if stopped_c:
                    ops.start([cname])
                    restarted.append(cname)
                    run.info(f"Container {cname} wieder gestartet")
            if state is None:
                run.warn(f"Container {cname} gibt es auf diesem Rechner nicht – nach der Wiederherstellung "
                         "im Compose-Verzeichnis 'docker compose up -d' ausführen")
        run.summary = {"safety": safety.name, "items": len(items), "restarted": restarted}
    except Exception as ex:
        run.error(f"Wiederherstellung fehlgeschlagen: {ex}")
    run.finish()
    return run


def _restore_item(ops: HostOps, run: Run, it: dict, src: Path, safety: Path, stamp: str, prefix: str = "") -> None:
    kind = it["kind"]
    label = LABELS.get(kind, kind)
    if not src.is_file():
        run.error(f"{prefix}{label}: Datei {it['file']} fehlt in der Sicherung")
        return
    try:
        if kind == "database":
            try:
                n = ops.dump_database(safety / "eegabrechnung.dump")
                run.info(f"{prefix}aktuelle Datenbank gesichert ({_fmt(n)})")
            except Exception as ex:
                run.warn(f"{prefix}aktuelle Datenbank nicht als Datei gesichert ({ex}) – sie wird umbenannt aufbewahrt")
            res = ops.restore_database(src, stamp)
            if res["kept_as"]:
                run.info(f"{prefix}bisherige Datenbank bleibt als '{res['kept_as']}' im Postgres erhalten")
            st = res["stats"]
            run.info(f"{prefix}Datenbank eingespielt: {st.get('eegs', '?')} EEGs, {st.get('members', '?')} Mitglieder, "
                     f"{st.get('energy_readings', '?')} Messwerte, Schema {st.get('schema_version', '?')}")
            if res["rc"] not in ("0", "?"):
                run.warn(f"{prefix}pg_restore meldete Hinweise: " + " | ".join(res["messages"][-3:]))
        elif kind in ("volume", "extra_volume"):
            v = it["volume"]
            dest = safety / ("extra/" + slug(it.get("container", "")) if kind == "extra_volume" else "files") \
                / f"{ops.archive_name(v)}.tar.gz"
            try:
                n = ops.archive_volume(v, dest)
                run.info(f"{prefix}aktueller Stand von {v} gesichert ({_fmt(n)})")
            except Exception as ex:
                run.warn(f"{prefix}{v}: aktueller Stand nicht sicherbar ({ex}) – vermutlich noch nicht vorhanden")
            ops.restore_volume(v, src)
            run.info(f"{prefix}{v} wiederhergestellt")
        elif kind in ("app_config", "extra_config"):
            directory = ops.compose_dir if kind == "app_config" else it["dir"]
            with tarfile.open(src, "r:gz") as t:
                names = sorted({m.name.split("/")[0] for m in t.getmembers() if m.name not in (".", "./")})
            dest = safety / ("config/app-config.tar.gz" if kind == "app_config"
                             else f"extra/{slug(it.get('container', ''))}/compose-config.tar.gz")
            ops.archive_dir_files(directory, names, dest)
            run.info(f"{prefix}aktuelle Konfiguration in {directory} gesichert")
            ops.restore_dir_files(directory, src)
            run.info(f"{prefix}{label} wiederhergestellt ({', '.join(names)}) – wirksam nach "
                     f"'docker compose up -d' in {directory}")
        elif kind == "extra_database":
            eng = it.get("engine", "postgres")
            n = ops.dump_container_db(it["container"], eng, safety / f"extra/{slug(it['container'])}/database.sql.gz")
            run.info(f"{prefix}aktuelle Datenbank gesichert ({_fmt(n)})")
            kept = ops.restore_container_db(it["container"], eng, src, stamp)
            for k in kept:
                run.info(f"{prefix}bisherige Datenbank umbenannt: {k}")
            run.info(f"{prefix}Datenbank eingespielt")
    except Exception as ex:
        run.error(f"{prefix}{label} fehlgeschlagen: {ex}")
