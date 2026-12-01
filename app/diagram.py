"""Übersichtszeichnung (SVG) aus der Konfiguration: wer mit wem spricht, was wohin
gesichert wird, Zeitpläne – eingefärbt nach dem Ergebnis der letzten Läufe."""
from __future__ import annotations

import re
from html import escape
from typing import Optional

from .config import AppConfig, InstanceConfig, TargetConfig

COL = {"ok": "#2f7d4f", "warning": "#a86400", "failed": "#b3261e", "none": "#8a948e", "off": "#c4cac6"}
FILL = {"ok": "#f1f8f3", "warning": "#fff7ea", "failed": "#fdf0ef", "none": "#ffffff", "off": "#f7f8f7"}
DAYS = {"0": "So", "1": "Mo", "2": "Di", "3": "Mi", "4": "Do", "5": "Fr", "6": "Sa", "7": "So"}
TYPE = {"smb": "NAS / Windows-Freigabe", "sftp": "SFTP-Server", "s3": "S3-Cloudspeicher", "local": "Laufwerk"}
PROTO = {"ftp": "FTP", "ftps": "FTPS", "ftps-implicit": "FTPS", "sftp": "SFTP"}


def describe_cron(c: str) -> str:
    c = (c or "").strip()
    if m := re.fullmatch(r"(\d+) (\d+) \* \* \*", c):
        return f"täglich {int(m[2]):02d}:{int(m[1]):02d}"
    if m := re.fullmatch(r"(\d+) \*/(\d+) \* \* \*", c):
        return f"alle {m[2]} h"
    if m := re.fullmatch(r"(\d+) (\d+) \* \* ([0-7])", c):
        return f"{DAYS[m[3]]} {int(m[2]):02d}:{int(m[1]):02d}"
    return c


def _host(inst: InstanceConfig) -> str:
    if inst.host_access == "local":
        return "dieser Rechner (Docker)"
    if inst.ssh is None:
        return inst.api.url
    if inst.ssh.host == "host.docker.internal":
        return "dieser Rechner"
    return inst.ssh.host or "?"


def _target_lines(t: TargetConfig) -> list[str]:
    if t.type == "smb":
        where = f"\\\\{t.host}\\{t.share}"
    elif t.type == "sftp":
        where = f"{t.user}@{t.host}"
    elif t.type == "s3":
        where = f"{t.bucket} · {(t.endpoint or 'AWS').replace('https://', '')}"
    else:
        where = t.path
    lines = [TYPE.get(t.type, t.type), where]
    lines.append(("verschlüsselt" if t.encrypt else "unverschlüsselt") + ("" if t.enabled else " · deaktiviert"))
    return lines


def _wrap(s: str, w: int, indent: str = "   ") -> list[str]:
    n = int((w - 28) / 6.3)
    if len(s) <= n:
        return [s]
    out, cur = [], ""
    for word in re.split(r"(?<=[ ,])", s):
        if len(cur) + len(word) > n and cur:
            out.append(cur.rstrip())
            cur = indent + word.lstrip()
        else:
            cur += word
    if cur.strip():
        out.append(cur.rstrip())
    return out


class Node:
    def __init__(self, key, title, lines, status="none", icon="", w=290, rows=None, rows_title="", rows_note=""):
        self.key, self.title, self.status, self.icon = key, title, status, icon
        self.w = w
        self.lines = [x for line in lines for x in _wrap(line, w)]
        # Container-Zeilen: {"name", "state", "tag"}
        self.rows = rows or []
        self.rows_title, self.rows_note = rows_title, rows_note
        self.x = self.y = 0
        self.h = 34 + 17 * len(self.lines)
        if self.rows or self.rows_note:
            self.h += 30 + 16 * len(self.rows) + (16 if self.rows_note else 0)


def _col(nodes: list[Node], x: int, top: int, total: int, gap: int = 22):
    h = sum(n.h for n in nodes) + gap * max(len(nodes) - 1, 0)
    y = top + max((total - h) // 2, 0)
    for n in nodes:
        n.x, n.y = x, y
        y += n.h + gap


STATE_COL = {"running": "#2f7d4f", "restarting": "#a86400", "paused": "#a86400", "exited": "#b3261e",
             "dead": "#b3261e", "created": "#8a948e", "?": "#c4cac6"}


def _container_rows(cfg: AppConfig, key: str, inv: dict) -> tuple[list, str]:
    inst = cfg.instances[key]
    data = (inv or {}).get(key)
    extra = inst.compose.extra_containers
    rows = []
    if not data:
        rows = [{"name": n, "state": "?", "tag": "Backup"} for n in extra]
        return rows, "Container: nach der nächsten Prüfung sichtbar"
    for c in data.get("containers", []):
        rows.append({"name": c["name"], "state": c.get("state", "?"), "tag": "eegabrechnung"})
    others = {o["name"]: o for o in data.get("others", [])}
    for n in extra:
        rows.append({"name": n, "state": others.get(n, {}).get("state", "fehlt"), "tag": "Backup"})
    rest = [o for o in data.get("others", []) if o["name"] not in extra]
    note = f"+ {len(rest)} weitere Container (nicht gesichert)" if rest else ""
    return rows, note


def build_svg(cfg: AppConfig, status: Optional[dict] = None, inventory: Optional[dict] = None) -> str:
    status = status or {}
    left: list[Node] = []
    right: list[Node] = []
    edges: list[tuple] = []  # (from, to, label lines, status, dashed)

    # ---- Quellen: alle Produktiv-Instanzen (gesichert und/oder geprüft)
    prods = list(dict.fromkeys(cfg.backup_sources + (cfg.check_instances if cfg.checks.enabled else [])))
    for key in prods:
        p = cfg.instances[key]
        lines = [_host(p), p.compose.dir or "Verzeichnis: automatisch", f"Benutzer: {p.api.email or '–'}"]
        st = status.get(f"prod:{key}", status.get("prod", "none"))
        rows, note = _container_rows(cfg, key, inventory or {}) if p.host_access != "none" else ([], "")
        left.append(Node(f"prod:{key}", f"eegabrechnung · {p.label or key}", lines, st, w=310,
                         rows=rows, rows_note=note))
    if cfg.websites.sites:
        for s in cfg.websites.sites:
            st = status.get(f"site:{s.name}", "none") if cfg.websites.enabled and s.enabled else "off"
            left.append(Node(f"site:{s.name}", f"Website · {s.label or s.name}",
                             [f"{PROTO.get(s.protocol, s.protocol)}://{s.host or '?'}{s.path}",
                              f"Benutzer: {s.user or '–'}"], st))

    # ---- Ziele
    if cfg.replication.enabled:
        for tk in dict.fromkeys(j.target for j in cfg.replication.jobs):
            t = cfg.instances[tk]
            src = ", ".join(cfg.label(j.source) for j in cfg.replication.jobs if j.target == tk)
            right.append(Node(f"standby:{tk}", f"Standby · {t.label or tk}",
                              [_host(t), f"Benutzer: {t.api.email or '–'}", f"Kopie von: {src}"],
                              status.get(f"standby:{tk}", status.get("standby", "none"))))
    for t in cfg.backup.targets:
        st = status.get(f"target:{t.name}", "none") if t.enabled and cfg.backup.enabled else "off"
        right.append(Node(f"target:{t.name}", f"Speicherort · {t.name}", _target_lines(t), st))
    n = cfg.notifications
    nl = []
    if n.email:
        nl.append("E-Mail an " + ", ".join(n.email.to[:2]) + (" …" if len(n.email.to) > 2 else ""))
    if n.healthcheck_url:
        nl.append("Healthcheck " + re.sub(r"^https?://([^/]+).*", r"\1", n.healthcheck_url))
    if n.webhook_url:
        nl.append("Webhook " + re.sub(r"^https?://([^/]+).*", r"\1", n.webhook_url))
    if nl:
        when = {"failure": "bei Problemen", "always": "nach jedem Lauf", "never": "nie"}[n.send]
        right.append(Node("notify", f"Benachrichtigung ({when})", nl, "none" if n.send != "never" else "off"))

    # ---- Appliance (Mitte)
    b = cfg.backup
    app_lines = [f"Lokale Sicherungen: {b.retention.daily} T / {b.retention.weekly} W / {b.retention.monthly} M"]
    if b.enabled:
        what = [w for w, on in (("EEG-Export", b.eeg_export.enabled), ("Datenbank", b.database.enabled),
                                ("Dateien", b.files.enabled), ("Einstellungen", b.app_config.enabled)) if on]
        app_lines.append(f"Backup {describe_cron(b.schedule)}: " + ", ".join(what))
    else:
        app_lines.append("Backup ausgeschaltet")
    if cfg.checks.enabled:
        auto = [a for a, on in (("EDA-Abruf", cfg.checks.auto_poll_eda), ("Daten anfordern", cfg.checks.auto_request_missing),
                                ("Abrechnungsentwurf", cfg.checks.auto_billing_draft)) if on]
        app_lines.append(f"Prüfung {describe_cron(cfg.checks.schedule)}" + (f" + {', '.join(auto)}" if auto else ""))
    if cfg.replication.enabled:
        app_lines.append(f"Replikation {describe_cron(cfg.replication.schedule)}")
    if cfg.websites.enabled and cfg.websites.sites:
        app_lines.append(f"Websites {describe_cron(cfg.websites.schedule)}")
    appn = Node("app", "Backup-Appliance", app_lines, status.get("app", "none"), w=340)

    # ---- Kanten
    for nd in left:
        if not nd.key.startswith("prod:"):
            continue
        k = nd.key[5:]
        p = cfg.instances[k]
        lab = []
        if k in cfg.backup_sources and b.enabled:
            lab.append("SSH · API-Export je EEG")
            if p.host_access != "none":
                lab.append("pg_dump · Volumes · .env")
        if cfg.checks.enabled and k in cfg.check_instances:
            lab.append("Prüfungen · Aufgaben")
        edges.append((nd, appn, lab or ["nicht eingebunden"], nd.status, not lab))
    for nd in left:
        if not nd.key.startswith("site:"):
            continue
        s = next(x for x in cfg.websites.sites if f"site:{x.name}" == nd.key)
        edges.append((nd, appn, [f"{PROTO.get(s.protocol, s.protocol)} · Spiegel + Stände"], nd.status, nd.status == "off"))
    for nd in right:
        if nd.key.startswith("standby:"):
            lab = [f"Restore je EEG · {describe_cron(cfg.replication.schedule)}"]
        elif nd.key == "notify":
            lab = ["Meldungen"]
        else:
            t = next(x for x in cfg.backup.targets if f"target:{x.name}" == nd.key)
            lab = [f"{t.type.upper()}" + (" · verschlüsselt" if t.encrypt else "")]
        edges.append((appn, nd, lab, nd.status, nd.status == "off"))

    # ---- Layout
    gap = 22
    hl = sum(x.h for x in left) + gap * (len(left) - 1)
    hr = sum(x.h for x in right) + gap * max(len(right) - 1, 0)
    total = max(hl, hr, appn.h, 140)
    top = 40
    xl, xc = 20, 20 + 310 + 190
    xr = xc + appn.w + 200
    _col(left, xl, top, total)
    _col(right, xr, top, total)
    _col([appn], xc, top, total)
    W, H = xr + 290 + 20, top + total + 30

    out = [f'<svg viewBox="0 0 {W} {H}" xmlns="http://www.w3.org/2000/svg" class="diagram" role="img" '
           f'aria-label="Übersicht der Verbindungen" font-family="system-ui,-apple-system,Segoe UI,sans-serif">',
           '<defs>' + "".join(
               f'<marker id="ar-{k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
               f'<path d="M0,0 L10,5 L0,10 z" fill="{c}"/></marker>' for k, c in COL.items()) + '</defs>',
           f'<text x="{xl}" y="22" font-size="13" fill="#66706a">Quellen</text>',
           f'<text x="{xc}" y="22" font-size="13" fill="#66706a">Diese Appliance</text>',
           f'<text x="{xr}" y="22" font-size="13" fill="#66706a">Ziele</text>']
    ins = [e for e in edges if e[1] is appn]
    outs = [e for e in edges if e[0] is appn]
    for a, z, label, st, dashed in edges:
        x1, y1, x2, y2 = a.x + a.w, a.y + a.h / 2, z.x, z.y + z.h / 2
        # Anschlusspunkte an der Appliance verteilen, damit sich Pfeile nicht treffen
        if z is appn:
            i = next(k for k, e in enumerate(ins) if e[0] is a)
            y2 = appn.y + appn.h * (i + 1) / (len(ins) + 1)
        if a is appn:
            i = next(k for k, e in enumerate(outs) if e[1] is z)
            y1 = appn.y + appn.h * (i + 1) / (len(outs) + 1)
        mx = (x1 + x2) / 2
        col = COL.get(st if not dashed else "off", COL["none"])
        mk = st if not dashed else "off"
        dash = ' stroke-dasharray="6 5"' if dashed else ""
        out.append(f'<path d="M{x1},{y1} C{mx},{y1} {mx},{y2} {x2 - 2},{y2}" fill="none" stroke="{col}" '
                   f'stroke-width="2"{dash} marker-end="url(#ar-{mk})"/>')
        ly = (y1 + y2) / 2 - 8 * (len(label) - 1)
        lw = min(max(len(s) for s in label) * 6.2 + 12, 190)
        out.append(f'<rect x="{mx - lw / 2}" y="{ly - 12}" width="{lw}" height="{16 * len(label) + 4}" rx="4" '
                   f'fill="#ffffff" fill-opacity="0.92"/>')
        for i, s in enumerate(label):
            out.append(f'<text x="{mx}" y="{ly + 16 * i}" font-size="11" text-anchor="middle" fill="#3c4641">{escape(s)}</text>')
    for nd in [*left, appn, *right]:
        st = nd.status
        dash = ' stroke-dasharray="5 4"' if st == "off" else ""
        sw = 2 if st not in ("none", "off") else 1.3
        out.append(f'<g><rect x="{nd.x}" y="{nd.y}" width="{nd.w}" height="{nd.h}" rx="9" fill="{FILL.get(st, "#fff")}" '
                   f'stroke="{COL.get(st, COL["none"])}" stroke-width="{sw}"{dash}/>')
        out.append(f'<circle cx="{nd.x + 16}" cy="{nd.y + 19}" r="5" fill="{COL.get(st, COL["none"])}"/>')
        out.append(f'<text x="{nd.x + 28}" y="{nd.y + 23}" font-size="13" font-weight="600" fill="#1d2521">'
                   f'{escape(_clip(nd.title, nd.w))}</text>')
        for i, s in enumerate(nd.lines):
            out.append(f'<text x="{nd.x + 14}" y="{nd.y + 44 + 17 * i}" font-size="11.5" fill="#4b5550">'
                       f'{escape(_clip(s, nd.w))}</text>')
        if nd.rows or nd.rows_note:
            y0 = nd.y + 34 + 17 * len(nd.lines) + 6
            out.append(f'<line x1="{nd.x + 12}" y1="{y0}" x2="{nd.x + nd.w - 12}" y2="{y0}" stroke="#dde2de"/>')
            out.append(f'<text x="{nd.x + 14}" y="{y0 + 14}" font-size="10.5" font-weight="600" fill="#66706a">Container</text>')
            for i, r in enumerate(nd.rows):
                yy = y0 + 30 + 16 * i
                col = STATE_COL.get(r["state"], "#b3261e")
                out.append(f'<circle cx="{nd.x + 19}" cy="{yy - 4}" r="3.5" fill="{col}"><title>{escape(r["state"])}</title></circle>')
                backup = r["tag"] == "Backup"
                tw = 64 if backup else 0
                out.append(f'<text x="{nd.x + 28}" y="{yy}" font-size="11" fill="#1d2521">'
                           f'{escape(_clip(r["name"], nd.w - tw - 10))}</text>')
                if backup:
                    out.append(f'<rect x="{nd.x + nd.w - 74}" y="{yy - 11}" width="60" height="14" rx="7" fill="#e3edfb"/>'
                               f'<text x="{nd.x + nd.w - 44}" y="{yy - 1}" font-size="9.5" text-anchor="middle" fill="#1f5fbf">+ Backup</text>')
            if nd.rows_note:
                yy = y0 + 30 + 16 * len(nd.rows)
                out.append(f'<text x="{nd.x + 14}" y="{yy}" font-size="10.5" fill="#8a948e">{escape(_clip(nd.rows_note, nd.w))}</text>')
        out.append("</g>")
    out.append("</svg>")
    return "\n".join(out)


def _clip(s: str, w: int) -> str:
    n = int((w - 24) / 6.1)
    return s if len(s) <= n else s[: n - 1] + "…"


def status_from_runs(cfg: AppConfig, runs: dict) -> dict:
    """Leitet die Farben aus den letzten Läufen ab. runs: kind -> letzter Lauf (oder None)."""
    norm = {"ok": "ok", "warning": "warning", "failed": "failed"}
    st: dict = {}
    b, r, w, c = runs.get("backup"), runs.get("replication"), runs.get("website"), runs.get("checks")
    if c:
        st["prod"] = norm.get(c["status"], "none")
        for k in cfg.instances:
            fs = [f for f in c["summary"].get("findings", []) if f.get("instance") == k]
            if fs:
                st[f"prod:{k}"] = ("failed" if any(f["status"] == "fail" for f in fs)
                                   else "warning" if any(f["status"] == "warn" for f in fs) else "ok")
    elif b:
        st["prod"] = norm.get(b["status"], "none")
    if b:
        for name, res in (b["summary"].get("targets") or {}).items():
            st[f"target:{name}"] = "ok" if res == "ok" else "failed"
    if r:
        st["standby"] = "failed" if r["summary"].get("failed") else norm.get(r["status"], "none")
    if w:
        for name, res in (w["summary"].get("sites") or {}).items():
            st[f"site:{name}"] = "ok" if res == "ok" else "failed"
    worst = [x["status"] for x in (b, r, w, c) if x]
    st["app"] = "failed" if "failed" in worst else ("warning" if "warning" in worst else ("ok" if worst else "none"))
    return st
