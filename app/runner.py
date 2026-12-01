"""Startet Jobs (im Hintergrund, nie zwei gleichzeitig) und plant sie per Cron."""
from __future__ import annotations

import logging
import os
import threading
from typing import Callable, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import AppConfig, load_config
from .jobs import JOB_LOCK
from .jobs.backup import run_backup
from .jobs.hostrestore import run_host_restore
from .jobs.replicate import run_replication, run_restore
from .jobs.website import run_website_backup, run_website_restore
from .jobs.checks import run_checks
from .notify import notify

log = logging.getLogger("eegbackup")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "")
_current: dict = {"kind": None}


def current_job() -> Optional[str]:
    return _current["kind"]


def _execute(kind: str, fn: Callable, cfg: AppConfig, *args, **kw):
    if not JOB_LOCK.acquire(blocking=False):
        log.warning("%s übersprungen: es läuft bereits ein Job (%s)", kind, _current["kind"])
        return None
    _current["kind"] = kind
    try:
        run = fn(cfg, *args, **kw)
        notify(cfg, run.id, PUBLIC_URL)
        return run
    except Exception:
        log.exception("%s abgestürzt", kind)
    finally:
        _current["kind"] = None
        JOB_LOCK.release()


def start(kind: str, trigger: str = "manual", **kw) -> bool:
    """Startet einen Job im Hintergrund. False, wenn bereits einer läuft."""
    if JOB_LOCK.locked():
        return False
    cfg = load_config()
    fn = {"backup": run_backup, "replication": run_replication, "restore": run_restore,
          "website": run_website_backup, "website-restore": run_website_restore, "checks": run_checks,
          "host-restore": run_host_restore}[kind]
    if kind == "restore":
        args = (kw["backup_name"], kw["eeg_id"], kw["instance"], kw.get("target_eeg_id"), kw.get("create", False))
    elif kind == "website":
        args = (kw.get("only"),)
    elif kind == "host-restore":
        args = (kw["backup_name"], kw["files"], kw["instance"])
    elif kind == "checks":
        args = ()
    elif kind == "website-restore":
        args = (kw["site"], kw["snap"], kw["path"], kw["target_site"], kw["mode"], kw["dry_run"])
    else:
        args = ()
    if kind == "website":  # trigger steht vor "only"
        args = (trigger, *args)
        kwargs = {}
    elif kind == "checks":
        kwargs = {"trigger": trigger, "action": kw.get("action"), "action_eeg": kw.get("action_eeg"),
                  "action_instance": kw.get("action_instance")}
    else:
        kwargs = {"trigger": trigger}
    threading.Thread(target=_execute, args=(kind, fn, cfg, *args), kwargs=kwargs,
                     daemon=True, name=f"job-{kind}").start()
    return True


def run_sync(kind: str, trigger: str = "manual"):
    """Für die Kommandozeile: Job im Vordergrund ausführen."""
    cfg = load_config()
    fn = {"backup": run_backup, "replication": run_replication, "website": run_website_backup,
          "checks": run_checks,
          "host-restore": run_host_restore}[kind]
    return _execute(kind, fn, cfg, trigger=trigger)


class Scheduler:
    def __init__(self):
        self.s = BackgroundScheduler()
        self.s.start()
        self.error: Optional[str] = None

    def reload(self):
        self.s.remove_all_jobs()
        self.error = None
        try:
            cfg = load_config()
        except FileNotFoundError:
            self.error = "noch keine Konfiguration gespeichert"
            return
        except Exception as e:
            self.error = f"Konfiguration ungültig: {e}"
            return
        try:
            if cfg.backup.enabled:
                self.s.add_job(_scheduled, CronTrigger.from_crontab(cfg.backup.schedule, timezone=cfg.timezone),
                               args=["backup"], id="backup", misfire_grace_time=3600, coalesce=True)
            if cfg.replication.enabled:
                self.s.add_job(_scheduled, CronTrigger.from_crontab(cfg.replication.schedule, timezone=cfg.timezone),
                               args=["replication"], id="replication", misfire_grace_time=3600, coalesce=True)
            if cfg.checks.enabled:
                self.s.add_job(_scheduled, CronTrigger.from_crontab(cfg.checks.schedule, timezone=cfg.timezone),
                               args=["checks"], id="checks", misfire_grace_time=3600, coalesce=True)
            if cfg.websites.enabled and cfg.websites.sites:
                self.s.add_job(_scheduled, CronTrigger.from_crontab(cfg.websites.schedule, timezone=cfg.timezone),
                               args=["website"], id="website", misfire_grace_time=3600, coalesce=True)
        except Exception as e:
            self.error = f"Zeitplan ungültig: {e}"

    def next_runs(self) -> dict:
        return {j.id: j.next_run_time for j in self.s.get_jobs()}


def _scheduled(kind: str):
    try:
        cfg = load_config()
    except Exception as e:
        log.error("geplanter %s: Konfiguration ungültig: %s", kind, e)
        return
    fn = {"backup": run_backup, "replication": run_replication, "website": run_website_backup,
          "checks": run_checks,
          "host-restore": run_host_restore}[kind]
    _execute(kind, fn, cfg, trigger="schedule")
