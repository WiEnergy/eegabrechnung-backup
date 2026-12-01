"""Laufprotokolle und EEG-Zuordnungen (SQLite unter DATA_DIR/state.db)."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

from .config import DATA_DIR

log = logging.getLogger("eegbackup")
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,            -- backup | replication | restore | test
  trigger TEXT NOT NULL,         -- schedule | manual
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,          -- running | ok | warning | failed
  summary TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS run_logs (
  run_id INTEGER NOT NULL,
  ts TEXT NOT NULL,
  level TEXT NOT NULL,
  msg TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS run_logs_run ON run_logs(run_id);
CREATE TABLE IF NOT EXISTS eda_requests (
  zaehlpunkt TEXT NOT NULL,
  eeg_id TEXT NOT NULL,
  date_from TEXT NOT NULL,
  date_to TEXT NOT NULL,
  requested_at TEXT NOT NULL,
  result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eeg_map (
  source_instance TEXT NOT NULL,
  target_instance TEXT NOT NULL,
  source_id TEXT NOT NULL,
  target_id TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '',
  last_replicated_at TEXT,
  last_status TEXT,
  last_message TEXT,
  PRIMARY KEY (source_instance, target_instance, source_id)
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with _lock:
        con = sqlite3.connect(DATA_DIR / "state.db")
        con.row_factory = sqlite3.Row
        try:
            con.executescript(SCHEMA)
            yield con
            con.commit()
        finally:
            con.close()


class Run:
    """Ein Job-Lauf mit Protokoll. Status: ok, warning (Teilfehler) oder failed."""

    def __init__(self, kind: str, trigger: str):
        self.kind = kind
        self.trigger = trigger
        self.summary: dict[str, Any] = {}
        self.warnings = 0
        self.errors = 0
        with db() as con:
            cur = con.execute(
                "INSERT INTO runs(kind, trigger, started_at, status) VALUES (?,?,?, 'running')",
                (kind, trigger, now()),
            )
            self.id = cur.lastrowid

    def _log(self, level: str, msg: str):
        getattr(log, level.lower(), log.info)("[%s #%s] %s", self.kind, self.id, msg)
        with db() as con:
            con.execute("INSERT INTO run_logs VALUES (?,?,?,?)", (self.id, now(), level, msg))

    def info(self, msg: str):
        self._log("INFO", msg)

    def warn(self, msg: str):
        self.warnings += 1
        self._log("WARNING", msg)

    def error(self, msg: str):
        self.errors += 1
        self._log("ERROR", msg)

    @property
    def status(self) -> str:
        if self.errors:
            return "failed"
        return "warning" if self.warnings else "ok"

    def finish(self, status: Optional[str] = None) -> str:
        st = status or self.status
        with db() as con:
            con.execute(
                "UPDATE runs SET finished_at=?, status=?, summary=? WHERE id=?",
                (now(), st, json.dumps(self.summary, default=str), self.id),
            )
        return st


def list_runs(limit: int = 50, kind: Optional[str] = None) -> list[dict]:
    with db() as con:
        q = "SELECT * FROM runs"
        args: list = []
        if kind:
            q += " WHERE kind=?"
            args.append(kind)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        rows = [dict(r) for r in con.execute(q, args)]
    for r in rows:
        r["summary"] = json.loads(r["summary"] or "{}")
    return rows


def get_run(run_id: int) -> Optional[dict]:
    with db() as con:
        r = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["summary"] = json.loads(d["summary"] or "{}")
        d["logs"] = [dict(x) for x in con.execute(
            "SELECT ts, level, msg FROM run_logs WHERE run_id=? ORDER BY rowid", (run_id,))]
    return d


def last_run(kind: str) -> Optional[dict]:
    rows = list_runs(1, kind)
    return rows[0] if rows else None


def mark_interrupted_runs():
    """Beim Start: Läufe, die beim letzten Beenden noch liefen, als abgebrochen markieren."""
    with db() as con:
        con.execute("UPDATE runs SET status='failed', finished_at=? WHERE status='running'", (now(),))


# ------------------------------------------------------------------ EEG-Zuordnung

def get_mapping(src_inst: str, tgt_inst: str, source_id: str) -> Optional[str]:
    with db() as con:
        r = con.execute(
            "SELECT target_id FROM eeg_map WHERE source_instance=? AND target_instance=? AND source_id=?",
            (src_inst, tgt_inst, source_id)).fetchone()
    return r["target_id"] if r else None


def set_mapping(src_inst: str, tgt_inst: str, source_id: str, target_id: str, name: str):
    with db() as con:
        con.execute(
            """INSERT INTO eeg_map(source_instance, target_instance, source_id, target_id, name)
               VALUES (?,?,?,?,?)
               ON CONFLICT(source_instance, target_instance, source_id)
               DO UPDATE SET target_id=excluded.target_id, name=excluded.name""",
            (src_inst, tgt_inst, source_id, target_id, name))


def delete_mapping(src_inst: str, tgt_inst: str, source_id: str):
    with db() as con:
        con.execute("DELETE FROM eeg_map WHERE source_instance=? AND target_instance=? AND source_id=?",
                    (src_inst, tgt_inst, source_id))


def record_replication(src_inst: str, tgt_inst: str, source_id: str, status: str, message: str):
    with db() as con:
        con.execute(
            """UPDATE eeg_map SET last_replicated_at=?, last_status=?, last_message=?
               WHERE source_instance=? AND target_instance=? AND source_id=?""",
            (now(), status, message, src_inst, tgt_inst, source_id))


def list_mappings() -> list[dict]:
    with db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM eeg_map ORDER BY name")]


# ------------------------------------------------------------------ EDA-Anforderungen

def last_eda_request(zaehlpunkt: str) -> Optional[str]:
    with db() as con:
        r = con.execute("SELECT max(requested_at) m FROM eda_requests WHERE zaehlpunkt=? AND result='ok'",
                        (zaehlpunkt,)).fetchone()
    return r["m"] if r else None


def record_eda_request(zaehlpunkt: str, eeg_id: str, date_from: str, date_to: str, result: str):
    with db() as con:
        con.execute("INSERT INTO eda_requests VALUES (?,?,?,?,?,?)",
                    (zaehlpunkt, eeg_id, date_from, date_to, now(), result))


def list_eda_requests(limit: int = 100) -> list[dict]:
    with db() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM eda_requests ORDER BY requested_at DESC LIMIT ?", (limit,))]
