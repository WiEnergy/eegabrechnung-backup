"""Replikation: jede EEG der Quelle per Export/Restore in die Standby-Instanz übertragen.
Außerdem: einzelnes EEG-Backup aus einer lokalen Sicherung wiederherstellen."""
from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Optional

from ..api_client import ApiError, EegApi, count_sections, gunzip_to
from ..config import ALL_SECTIONS, DATA_DIR, AppConfig, InstanceConfig
from ..hostops import HostOps
from ..remote import api_endpoint
from ..state import Run, delete_mapping, get_mapping, record_replication, set_mapping
from .backup import find_export

TMP_DIR = DATA_DIR / "tmp"
VERIFY_SECTIONS = ["members", "meter_points", "tariff_schedules", "billing_runs", "invoices", "participations"]


def _resolve_target(cfg: AppConfig, run: Run, src_eeg: dict, tgt_api: EegApi,
                    tgt_list: list[dict], job) -> Optional[str]:
    rc = cfg.replication
    sid = str(src_eeg["id"])
    for m in rc.mappings:
        if m.source_id == sid:
            return m.target_id
    known = get_mapping(job.source, job.target, sid)
    if known:
        if any(str(e["id"]) == known for e in tgt_list):
            return known
        run.warn(f"EEG '{src_eeg['name']}': zugeordnete Standby-EEG {known} existiert nicht mehr")
        delete_mapping(job.source, job.target, sid)
    if rc.match_by_name:
        same = [e for e in tgt_list if e.get("name") == src_eeg.get("name")]
        if len(same) == 1:
            tid = str(same[0]["id"])
            set_mapping(job.source, job.target, sid, tid, src_eeg["name"])
            run.info(f"EEG '{src_eeg['name']}': vorhandene Standby-EEG {tid} (gleicher Name) zugeordnet")
            return tid
        if len(same) > 1:
            run.error(f"EEG '{src_eeg['name']}': mehrere Standby-EEGs mit gleichem Namen – Zuordnung in der Konfiguration festlegen")
            return None
    if rc.auto_create:
        created = tgt_api.create_eeg(src_eeg)
        tid = str(created["id"])
        set_mapping(job.source, job.target, sid, tid, src_eeg["name"])
        run.info(f"EEG '{src_eeg['name']}': in Standby neu angelegt ({tid})")
        return tid
    run.error(f"EEG '{src_eeg['name']}': keine Standby-EEG zugeordnet und auto_create ist aus")
    return None


def _check_versions(cfg: AppConfig, run: Run, job):
    s, t = cfg.instances[job.source], cfg.instances[job.target]
    if s.host_access == "none" or t.host_access == "none":
        return
    try:
        vs, vt = HostOps(s).app_version(), HostOps(t).app_version()
        if vs != vt:
            run.warn(f"Versionen unterschiedlich: Quelle {vs}, Standby {vt} – Standby aktualisieren, "
                     "sonst kann der Restore Felder verlieren oder scheitern")
        else:
            run.info(f"eegabrechnung-Version beider Instanzen: {vs}")
    except Exception as ex:
        run.warn(f"Versionsvergleich nicht möglich: {ex}")


def _verify(tgt_api: EegApi, tid: str, expected: dict, workdir: Path, sections: list[str]) -> list[str]:
    """Exportiert die Stammdaten der Ziel-EEG (ohne Messwerte) und vergleicht die Anzahlen
    der übertragenen Bereiche."""
    secs = [s for s in VERIFY_SECTIONS if s in sections]
    if not secs:
        return []
    check = workdir / "verify.json.gz"
    got = tgt_api.export(tid, check, secs)["counts"]
    check.unlink(missing_ok=True)
    return [f"{s}: erwartet {expected[s]}, Ziel {got[s]}" for s in secs if expected[s] != got[s]]


def replicate_one(cfg: AppConfig, run: Run, src_api: EegApi, tgt_api: EegApi,
                  src_eeg: dict, tid: str) -> dict:
    rc = cfg.replication
    name = src_eeg["name"]
    sections = list(rc.sections)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TMP_DIR) as td:
        wd = Path(td)
        gz = wd / "export.json.gz"
        t = time.time()
        info = src_api.export(str(src_eeg["id"]), gz, sections)
        limit = rc.max_upload_mb * 1024 * 1024
        if info["bytes"] > limit:
            msg = (f"Export {info['bytes']/1048576:.0f} MB größer als Upload-Grenze {rc.max_upload_mb} MB "
                   f"(eegabrechnung nimmt Restore-Dateien bis 256 MB an)")
            if rc.oversize == "fail" or "readings" not in sections:
                raise ApiError(msg)
            run.warn(f"EEG '{name}': {msg} – übertrage ohne Messwerte")
            sections = [s for s in sections if s != "readings"]
            info = src_api.export(str(src_eeg["id"]), gz, sections)
            if info["bytes"] > limit:
                raise ApiError(msg + " – auch ohne Messwerte")
        counts = info["counts"]
        raw = gunzip_to(gz, wd / f"{src_eeg['id']}.json")
        gz.unlink()
        res = tgt_api.restore(tid, raw)
        raw.unlink()
        diffs = _verify(tgt_api, tid, counts, wd, sections)
        dur = time.time() - t
        if diffs:
            raise ApiError("Prüfung nach Restore: " + "; ".join(diffs))
        return {"counts": {k: v for k, v in counts.items() if k != "_meta"},
                "restored": res.get("restored"), "sections": sections, "seconds": round(dur)}


def run_replication(cfg: AppConfig, trigger: str = "manual") -> Run:
    rc = cfg.replication
    run = Run("replication", trigger)
    results: dict[str, str] = {}
    if not rc.jobs:
        run.warn("keine Standby-Zuordnung eingerichtet")
    for job in rc.jobs:
        _replicate_job(cfg, run, job, results)
    run.summary = {"eegs": results, "ok": sum(v == "ok" for v in results.values()),
                   "failed": sum(v != "ok" for v in results.values()),
                   "jobs": [f"{j.source}→{j.target}" for j in rc.jobs]}
    st = run.finish()
    run.info(f"Replikation beendet: {st}")
    return run


def _replicate_job(cfg: AppConfig, run: Run, job, results: dict):
    rc = cfg.replication
    src_i: InstanceConfig = cfg.instances[job.source]
    tgt_i: InstanceConfig = cfg.instances[job.target]
    many = len(rc.jobs) > 1
    run.info(f"Replikation {cfg.label(job.source)} → {cfg.label(job.target)} gestartet (Bereiche: {', '.join(rc.sections)})")
    _check_versions(cfg, run, job)
    try:
        with api_endpoint(src_i) as su, api_endpoint(tgt_i) as tu, \
                EegApi(su, src_i.api) as src, EegApi(tu, tgt_i.api) as tgt:
            src_list = [e for e in src.list_eegs() if rc.eegs.matches(str(e["id"]), e.get("name", ""))]
            tgt_list = tgt.list_eegs()
            run.info(f"{len(src_list)} EEG(s) in der Quelle, {len(tgt_list)} in der Standby")
            for e in src_list:
                sid = str(e["id"])
                key = f"{cfg.label(job.source)}: {e['name']}" if many else e["name"]
                try:
                    tid = _resolve_target(cfg, run, e, tgt, tgt_list, job)
                    if not tid:
                        results[key] = "failed"
                        continue
                    if tid == sid and su == tu:
                        raise ApiError("Ziel ist identisch mit der Quelle")
                    r = replicate_one(cfg, run, src, tgt, e, tid)
                    c = r["counts"]
                    msg = (f"{c['members']} Mitglieder, {c['meter_points']} Zählpunkte, {c['invoices']} Rechnungen, "
                           f"{c['readings']} Messwerte" + ("" if "readings" in r["sections"] else " (ohne Messwerte)"))
                    run.info(f"EEG '{e['name']}' → {tid}: übertragen und geprüft in {r['seconds']}s – {msg}")
                    record_replication(job.source, job.target, sid, "ok", msg)
                    results[key] = "ok"
                except Exception as ex:
                    run.error(f"EEG '{e['name']}': {ex}")
                    record_replication(job.source, job.target, sid, "failed", str(ex)[:500])
                    results[key] = "failed"
    except Exception as ex:
        run.error(f"Replikation {cfg.label(job.source)} → {cfg.label(job.target)} nicht möglich: {ex}")


def run_restore(cfg: AppConfig, backup_name: str, eeg_id: str, instance: str,
                target_eeg_id: Optional[str], create: bool, trigger: str = "manual") -> Run:
    """Stellt ein EEG-Backup aus einer lokalen Sicherung in einer Instanz wieder her."""
    run = Run("restore", trigger)
    inst = cfg.instances[instance]
    src = find_export(backup_name, eeg_id)
    try:
        if not src:
            raise ApiError(f"EEG {eeg_id} nicht in Sicherung {backup_name}")
        counts = count_sections(src)
        meta = counts.get("_meta", {})
        run.info(f"Restore '{meta.get('eeg_name')}' aus Sicherung {backup_name} nach Instanz '{instance}'")
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=TMP_DIR) as td, api_endpoint(inst) as url, \
                EegApi(url, inst.api) as api:
            if create:
                import gzip
                import json
                import ijson  # type: ignore
                with gzip.open(src, "rb") as f:
                    eeg = next(ijson.items(f, "eeg"))
                target_eeg_id = str(api.create_eeg(json.loads(json.dumps(eeg, default=str)))["id"])
                run.info(f"neue EEG angelegt: {target_eeg_id}")
            if not target_eeg_id:
                raise ApiError("keine Ziel-EEG angegeben")
            raw = gunzip_to(src, Path(td) / "restore.json")
            res = api.restore(target_eeg_id, raw)
            run.info(f"wiederhergestellt: {res.get('restored')}, unverändert: {res.get('skipped')}")
            diffs = _verify(api, target_eeg_id, counts, Path(td), meta.get("included") or ALL_SECTIONS)
            if diffs:
                run.error("Prüfung: " + "; ".join(diffs))
            else:
                run.info("Prüfung der Anzahlen erfolgreich")
            run.summary = {"target_eeg_id": target_eeg_id, "restored": res.get("restored")}
    except Exception as ex:
        run.error(f"Restore fehlgeschlagen: {ex}")
    run.finish()
    return run


__all__ = ["run_replication", "run_restore", "ALL_SECTIONS"]
