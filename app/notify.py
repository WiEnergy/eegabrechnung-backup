"""Benachrichtigung per E-Mail, Webhook und Healthcheck-Ping."""
from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage

import httpx

from .config import AppConfig
from .state import get_run

log = logging.getLogger("eegbackup")
KIND = {"backup": "Backup", "replication": "Replikation", "restore": "Restore",
        "website": "Website-Sicherung", "website-restore": "Website-Wiederherstellung", "checks": "Prüfung", "host-restore": "Wiederherstellung (Datenbank/Container)"}


def notify(cfg: AppConfig, run_id: int, public_url: str = "") -> None:
    n = cfg.notifications
    run = get_run(run_id)
    if not run:
        return
    ok = run["status"] in ("ok", "warning")
    if n.healthcheck_url and run["kind"] in ("backup", "replication", "website", "checks"):
        url = n.healthcheck_url.rstrip("/") + ("" if ok else "/fail")
        try:
            httpx.post(url, content=_text(run, public_url)[:10000], timeout=15)
        except Exception as e:
            log.warning("Healthcheck-Ping fehlgeschlagen: %s", e)
    if n.send == "never" or (n.send == "failure" and run["status"] == "ok"):
        return
    subject = f"[{cfg.branding.name}] {KIND.get(run['kind'], run['kind'])} #{run['id']}: {run['status'].upper()}"
    body = _text(run, public_url)
    if n.webhook_url:
        try:
            httpx.post(n.webhook_url, json={"subject": subject, "text": body, "run": {
                k: run[k] for k in ("id", "kind", "status", "started_at", "finished_at", "summary")}},
                timeout=15)
        except Exception as e:
            log.warning("Webhook fehlgeschlagen: %s", e)
    if n.email:
        try:
            send_mail(cfg, subject, body)
        except Exception as e:
            log.warning("E-Mail fehlgeschlagen: %s", e)


def _text(run: dict, public_url: str) -> str:
    lines = [f"{KIND.get(run['kind'], run['kind'])} #{run['id']} – Status: {run['status']}",
             f"Start: {run['started_at']}  Ende: {run['finished_at']}", ""]
    for l in run["logs"]:
        if l["level"] != "INFO" or run["status"] != "ok":
            lines.append(f"{l['ts'][11:19]} {l['level']:7} {l['msg']}")
    if public_url:
        lines += ["", f"Details: {public_url.rstrip('/')}/runs/{run['id']}"]
    return "\n".join(lines)


def send_mail(cfg: AppConfig, subject: str, body: str) -> None:
    e = cfg.notifications.email
    assert e is not None
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, e.sender, ", ".join(e.to)
    msg.set_content(body)
    ctx = ssl.create_default_context()
    if e.ssl:
        s = smtplib.SMTP_SSL(e.host, e.port, context=ctx, timeout=30)
    else:
        s = smtplib.SMTP(e.host, e.port, timeout=30)
        if e.starttls:
            s.starttls(context=ctx)
    with s:
        if e.user:
            s.login(e.user, e.password or "")
        s.send_message(msg)
