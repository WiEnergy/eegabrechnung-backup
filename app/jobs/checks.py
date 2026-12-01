"""Prüfungen der eegabrechnung-Instanz und Routineaufgaben.

Prüfungen (nur lesend):
  * API erreichbar, Anmeldung
  * EDA-Worker: letzter Abruf, letzter Fehler
  * je Energiegemeinschaft: EDA-Fehler, abgelehnte/fehlerhafte EDA-Prozesse,
    Aktualität der Messdaten, fehlende Messdaten, Lücken-Warnungen,
    Abrechnung der Vorperiode (erledigt / möglich / Daten unvollständig)
  * Host: Container laufen, Speicherplatz
  * Appliance: Alter des letzten Backups / der letzten Replikation, Standby erreichbar

Routineaufgaben (schreibend, einzeln abschaltbar):
  * EDA-Postfach abrufen (poll-now)
  * fehlende Messdaten beim Netzbetreiber anfordern (CR_REQ_PT)
  * Abrechnungslauf der Vorperiode als Entwurf anlegen
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from ..api_client import EegApi
from ..config import AppConfig, ChecksConfig
from ..hostops import host_health
from ..remote import api_endpoint
from ..state import Run, last_eda_request, last_run, record_eda_request

VIENNA = ZoneInfo("Europe/Vienna")
PERIOD_NAMES = {"monthly": "Monat", "quarterly": "Quartal", "semiannual": "Halbjahr", "annual": "Jahr"}


# ------------------------------------------------------------------ Hilfen

def today() -> date:
    return datetime.now(VIENNA).date()


def _d(s: str) -> date:
    return date.fromisoformat(s[:10])


def _ts(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _vienna_date(s: str) -> date:
    t = _ts(s)
    return t.astimezone(VIENNA).date() if t and t.tzinfo else _d(s)


def previous_period(kind: str, ref: date) -> tuple[date, date]:
    """Letzte vollständig abgelaufene Abrechnungsperiode vor dem Stichtag."""
    months = {"monthly": 1, "quarterly": 3, "semiannual": 6, "annual": 12}.get(kind or "monthly", 1)
    idx = (ref.year * 12 + ref.month - 1) // months * months  # Beginn der laufenden Periode
    start_idx = idx - months
    start = date(start_idx // 12, start_idx % 12 + 1, 1)
    end_idx = idx
    end = date(end_idx // 12, end_idx % 12 + 1, 1) - timedelta(days=1)
    return start, end


def fmt_period(start: date, end: date) -> str:
    if start.month == end.month and start.year == end.year:
        return start.strftime("%m/%Y")
    return f"{start.strftime('%m/%Y')}–{end.strftime('%m/%Y')}"


def chunks(a: date, b: date, days: int) -> list[tuple[date, date]]:
    out, cur = [], a
    while cur <= b:
        e = min(b, cur + timedelta(days=max(days, 1) - 1))
        out.append((cur, e))
        cur = e + timedelta(days=1)
    return out


class Findings:
    """Ergebnisliste. instance/instance_label werden je geprüfter Instanz gesetzt."""

    def __init__(self, run: Run):
        self.run = run
        self.items: list[dict] = []
        self.instance: Optional[str] = None
        self.instance_label: Optional[str] = None

    def add(self, status: str, title: str, detail: str = "", eeg: Optional[dict] = None,
            action: Optional[dict] = None, link: Optional[str] = None):
        item = {"status": status, "title": title, "detail": detail,
                "eeg": eeg.get("name") if eeg else None, "eeg_id": str(eeg["id"]) if eeg else None,
                "instance": self.instance, "instance_label": self.instance_label}
        if action:
            item["action"] = dict(action, instance=self.instance)
        if link:
            item["link"] = link
        self.items.append(item)
        where = " · ".join(x for x in (self.instance_label, item["eeg"]) if x)
        msg = (f"[{where}] " if where else "") + title + (f" – {detail}" if detail else "")
        {"fail": self.run.error, "warn": self.run.warn}.get(status, self.run.info)(msg)


# ------------------------------------------------------------------ Prüfungen je EEG

def missing_ranges(api: EegApi, eeg_id: str) -> list[dict]:
    st, data = api.get(f"eegs/{eeg_id}/eda/zaehlerstandsgang/fehlende-daten")
    if st != 200 or not isinstance(data, dict):
        raise RuntimeError(f"fehlende Daten nicht abrufbar ({st})")
    out = []
    for it in data.get("items") or []:
        for r in it.get("missing_ranges") or []:
            out.append({"zaehlpunkt": it.get("zaehlpunkt"), "member": it.get("member_name", ""),
                        "from": _d(r["from"]), "to": _d(r["to"]), "category": r.get("category"),
                        "in_flight": bool(it.get("in_flight"))})
    return out


def billing_state(api: EegApi, eeg: dict, ranges: list[dict], ref: date) -> dict:
    kind = eeg.get("billing_period") or "monthly"
    start, end = previous_period(kind, ref)
    st, runs = api.get(f"eegs/{eeg['id']}/billing/runs")
    runs = runs if st == 200 and isinstance(runs, list) else []
    done = [r for r in runs if r.get("status") != "cancelled"
            and _vienna_date(r["period_start"]) <= start and _vienna_date(r["period_end"]) >= end]
    gaps = [r for r in ranges if r["from"] <= end and r["to"] >= start]
    return {"kind": kind, "start": start, "end": end, "runs": done,
            "incomplete_zp": sorted({g["zaehlpunkt"] for g in gaps})}


def check_eeg(cfg: ChecksConfig, api: EegApi, eeg: dict, f: Findings, ref: date) -> dict:
    eid = str(eeg["id"])
    since = datetime.now(timezone.utc) - timedelta(days=cfg.issue_lookback_days)
    ctx: dict = {"ranges": []}

    # EDA-Fehler (Dead-Letter)
    st, errs = api.get(f"eegs/{eid}/eda/errors", {"limit": 200})
    if st == 200 and isinstance(errs, list):
        recent = [e for e in errs if (_ts(e.get("created_at")) or since) >= since]
        if recent:
            f.add("warn", "EDA-Nachrichten mit Verarbeitungsfehler",
                  f"{len(recent)} in den letzten {cfg.issue_lookback_days} Tagen – in eegabrechnung unter EDA › Fehler prüfen", eeg)

    # EDA-Prozesse
    st, procs = api.get(f"eegs/{eid}/eda/processes")
    if st == 200 and isinstance(procs, list):
        bad = [p for p in procs if p.get("status") in ("error", "rejected")
               and (_ts(p.get("updated_at") or p.get("created_at")) or since) >= since]
        if bad:
            ex = ", ".join(f"{p.get('process_type')} {p.get('zaehlpunkt', '')[-13:]}" for p in bad[:5])
            f.add("warn", "EDA-Prozesse abgelehnt oder fehlerhaft", f"{len(bad)}: {ex}", eeg)
        now = datetime.now(timezone.utc)
        overdue = [p for p in procs if p.get("status") in ("pending", "sent", "first_confirmed")
                   and _ts(p.get("deadline_at")) and _ts(p.get("deadline_at")) < now]
        if overdue:
            f.add("warn", "EDA-Prozesse über der Frist", f"{len(overdue)} offene Prozesse mit überschrittener Frist", eeg)

    # Aktualität der Messdaten
    last = None
    for y in (ref.year, ref.year - 1):
        st, cov = api.get(f"eegs/{eid}/readings/coverage", {"year": y})
        days = [d for d in (cov.get("days") or [])] if st == 200 and isinstance(cov, dict) else []
        dates = [_d(d["date"]) for d in days if d.get("count")]
        if dates:
            last = max(dates)
            break
    if last is None:
        f.add("info", "Noch keine Messdaten", "", eeg)
    else:
        age = (ref - last).days
        if age > cfg.readings_max_age_days:
            f.add("warn", "Messdaten nicht aktuell", f"letzte Messwerte vom {last.strftime('%d.%m.%Y')} ({age} Tage alt)", eeg)
        else:
            f.add("ok", "Messdaten aktuell", f"bis {last.strftime('%d.%m.%Y')}", eeg)
    ctx["last_reading"] = last

    # Fehlende Messdaten
    try:
        ranges = missing_ranges(api, eid)
        ctx["ranges"] = ranges
        window_start = ref - timedelta(days=cfg.request_lookback_days)
        recent = [r for r in ranges if r["to"] >= window_start]
        if recent:
            zps = {r["zaehlpunkt"] for r in recent}
            flying = {r["zaehlpunkt"] for r in recent if r["in_flight"]}
            f.add("warn", "Fehlende Messdaten",
                  f"{len(zps)} Zählpunkt(e) mit Lücken in den letzten {cfg.request_lookback_days} Tagen"
                  + (f", davon {len(flying)} bereits angefordert" if flying else ""),
                  eeg, {"action": "request_missing", "label": "Fehlende Daten anfordern"})
        elif ranges:
            f.add("info", "Ältere Datenlücken", f"{len({r['zaehlpunkt'] for r in ranges})} Zählpunkt(e) mit Lücken vor dem {window_start.strftime('%d.%m.%Y')}", eeg)
        else:
            f.add("ok", "Messdaten vollständig", "", eeg)
    except Exception as ex:
        f.add("warn", "Fehlende Messdaten nicht prüfbar", str(ex), eeg)

    # Lücken-Warnungen von eegabrechnung
    st, gaps = api.get(f"eegs/{eid}/gap-alerts")
    if st == 200 and isinstance(gaps, list) and gaps:
        f.add("info", "Lücken-Warnungen verschickt", f"{len(gaps)} Zählpunkt(e) mit offener Warnung", eeg)

    # Abrechnung der Vorperiode
    try:
        b = billing_state(api, eeg, ctx["ranges"], ref)
        ctx["billing"] = b
        per = f"{PERIOD_NAMES.get(b['kind'], b['kind'])} {fmt_period(b['start'], b['end'])}"
        if b["runs"]:
            stat = ", ".join(sorted({r.get("status", "?") for r in b["runs"]}))
            f.add("ok", f"Abrechnung {per} erledigt", f"Lauf vorhanden ({stat})", eeg)
        elif b["incomplete_zp"]:
            f.add("warn", f"Abrechnung {per} noch nicht möglich",
                  f"Messdaten unvollständig bei {len(b['incomplete_zp'])} Zählpunkt(en)", eeg,
                  {"action": "request_missing", "label": "Fehlende Daten anfordern"})
        elif eeg.get("auto_billing_enabled"):
            f.add("info", f"Abrechnung {per} möglich",
                  f"Daten vollständig – die Auto-Abrechnung von eegabrechnung legt den Lauf am {eeg.get('auto_billing_day_of_month')}. an", eeg)
        else:
            f.add("warn", f"Abrechnung {per} möglich", "Daten vollständig, noch kein Abrechnungslauf", eeg,
                  {"action": "billing_draft", "label": "Entwurf anlegen"})
    except Exception as ex:
        f.add("warn", "Abrechnungsstand nicht prüfbar", str(ex), eeg)
    return ctx


# ------------------------------------------------------------------ Routineaufgaben

def poll_eda(api: EegApi, eeg_id: str) -> str:
    st, data = api.post(f"eegs/{eeg_id}/eda/poll-now")
    if st >= 400:
        raise RuntimeError(data.get("error") if isinstance(data, dict) else str(data))
    return "abgerufen"


def request_missing(cfg: ChecksConfig, api: EegApi, eeg: dict, ranges: list[dict], f: Findings,
                    ref: date, budget: list[int]) -> int:
    """Fordert fehlende Messdaten an. budget[0] = verbleibende Anforderungen dieses Laufs."""
    lo = ref - timedelta(days=cfg.request_lookback_days)
    hi = ref - timedelta(days=cfg.request_min_age_days)
    cool = datetime.now(timezone.utc) - timedelta(days=cfg.request_cooldown_days)
    sent = skipped = 0
    for r in sorted(ranges, key=lambda x: (x["zaehlpunkt"], x["from"])):
        a, b = max(r["from"], lo), min(r["to"], hi)
        if a > b:
            continue
        if r["in_flight"]:
            skipped += 1
            continue
        last = _ts(last_eda_request(r["zaehlpunkt"]))
        if last and last > cool:
            skipped += 1
            continue
        for ca, cb in chunks(a, b, cfg.request_chunk_days):
            if budget[0] <= 0:
                f.add("info", "Anforderungs-Limit erreicht",
                      f"max. {cfg.request_max_per_run} je Lauf – Rest beim nächsten Lauf", eeg)
                return sent
            st, data = api.post(f"eegs/{eeg['id']}/eda/zaehlerstandsgang",
                                {"zaehlpunkt": r["zaehlpunkt"], "date_from": ca.isoformat(), "date_to": cb.isoformat()})
            ok = st in (200, 201)
            record_eda_request(r["zaehlpunkt"], str(eeg["id"]), ca.isoformat(), cb.isoformat(),
                               "ok" if ok else f"{st}")
            if not ok:
                err = data.get("error") if isinstance(data, dict) else str(data)
                f.add("warn", "Anforderung abgelehnt", f"{r['zaehlpunkt']}: {err}", eeg)
                if st in (400, 403):  # z. B. Marktpartner-ID fehlt, Demo-Modus -> nicht weiter versuchen
                    return sent
                continue
            budget[0] -= 1
            sent += 1
    if sent:
        f.add("info", "Fehlende Messdaten angefordert", f"{sent} Anforderung(en) an den Netzbetreiber gesendet"
              + (f", {skipped} übersprungen (bereits angefordert)" if skipped else ""), eeg)
    elif skipped:
        f.add("info", "Keine neue Anforderung", f"{skipped} Lücke(n) bereits angefordert – Antwort abwarten", eeg)
    return sent


def billing_draft(api: EegApi, eeg: dict, b: dict, f: Findings) -> bool:
    st, data = api.post(f"eegs/{eeg['id']}/billing/run", {
        "period_start": b["start"].isoformat(), "period_end": b["end"].isoformat(),
        "billing_type": "", "force": False, "preview": False})
    per = fmt_period(b["start"], b["end"])
    if st == 200:
        n = data.get("invoices_created") if isinstance(data, dict) else None
        f.add("info", f"Abrechnungsentwurf {per} angelegt",
              f"{n if n is not None else '?'} Rechnung(en) – in eegabrechnung prüfen und finalisieren", eeg)
        return True
    err = data.get("error") if isinstance(data, dict) else str(data)
    f.add("warn", f"Abrechnungsentwurf {per} nicht angelegt", f"{st}: {err}", eeg)
    return False


# ------------------------------------------------------------------ Mitglieder & Zählpunkte

def check_members(api: EegApi, eeg: dict, f: Findings, ref: date) -> list[dict]:
    from .members import classify
    st, members = api.get(f"eegs/{eeg['id']}/members")
    if st != 200 or not isinstance(members, list):
        f.add("warn", "Mitglieder nicht prüfbar", f"Mitgliederliste nicht abrufbar ({st})", eeg)
        return []
    st, procs = api.get(f"eegs/{eeg['id']}/eda/processes")
    rows = classify(members, procs if st == 200 and isinstance(procs, list) else [], ref)
    for r in rows:
        r.update(eeg=eeg["name"], eeg_id=str(eeg["id"]), instance=f.instance, instance_label=f.instance_label)
    zp_total = sum(len(m.get("meter_points") or []) for m in members)
    active_members = sum(1 for m in members if (m.get("status") or "").upper() == "ACTIVE")
    probs = [r for r in rows if r["severity"] == "warn"]
    if probs:
        by: dict = {}
        for r in probs:
            by[r["category_label"]] = by.get(r["category_label"], 0) + 1
        f.add("warn", "Mitglieder & Zählpunkte mit Handlungsbedarf",
              ", ".join(f"{n}× {k}" for k, n in sorted(by.items(), key=lambda x: -x[1])), eeg,
              link=f"/members?eeg={eeg['id']}")
    others = [r for r in rows if r["severity"] != "warn"]
    f.add("ok" if not probs else "info", "Mitglieder & Zählpunkte",
          f"{active_members} aktive Mitglieder, {zp_total} Zählpunkte"
          + (f", {len(others)} Hinweis(e) (inaktiv, abgemeldet, in Bearbeitung)" if others else ""), eeg,
          link=f"/members?eeg={eeg['id']}")
    return rows


# ------------------------------------------------------------------ Lauf

def run_checks(cfg: AppConfig, trigger: str = "manual", action: Optional[str] = None,
               action_eeg: Optional[str] = None, action_instance: Optional[str] = None) -> Run:
    """Prüfungen ausführen. Ohne action: Routineaufgaben laut Konfiguration.
    Mit action (manuell aus der Oberfläche): nur diese Aufgabe, ggf. nur für eine Instanz/EEG."""
    run = Run("checks", trigger)
    f = Findings(run)
    keys = [action_instance] if action_instance else cfg.check_instances
    run.info("Prüfung von " + ", ".join(cfg.label(k) for k in keys) + (f" mit Aufgabe '{action}'" if action else ""))
    members: list[dict] = []
    eeg_count = 0
    for key in keys:
        f.instance, f.instance_label = key, cfg.label(key)
        rows, n = _check_instance(cfg, key, f, action, action_eeg, run)
        members += rows
        eeg_count += n
        if not action_eeg:
            _host_checks(cfg, key, f)
    f.instance = f.instance_label = None
    partial = bool(action_eeg or action_instance)
    if not partial:
        _appliance_checks(cfg, f)
    run.summary["eegs"] = eeg_count
    run.summary["partial"] = partial
    run.summary["findings"] = f.items
    run.summary["members"] = members
    run.summary["counts"] = {s: sum(1 for i in f.items if i["status"] == s) for s in ("ok", "info", "warn", "fail")}
    st = run.finish()
    run.info(f"Prüfung beendet: {st}")
    return run


def _check_instance(cfg: AppConfig, key: str, f: Findings, action, action_eeg, run: Run):
    c = cfg.checks
    inst = cfg.instances[key]
    ref = today()
    do_poll = action == "poll" or (action is None and c.auto_poll_eda)
    do_request = action == "request_missing" or (action is None and c.auto_request_missing)
    do_draft = action == "billing_draft" or (action is None and c.auto_billing_draft)
    budget = [c.request_max_per_run]
    members: list[dict] = []
    eegs: list = []
    try:
        with api_endpoint(inst) as url, EegApi(url, inst.api) as api:
            f.add("ok", "eegabrechnung erreichbar", f"Anmeldung als {inst.api.email}")
            eegs = [e for e in api.list_eegs() if c.eegs.matches(str(e["id"]), e.get("name", ""))]
            if action_eeg:
                eegs = [e for e in eegs if str(e["id"]) == action_eeg]
            uses_eda = any(e.get("eda_marktpartner_id") for e in eegs)

            if do_poll and uses_eda and eegs:
                try:
                    poll_eda(api, str(eegs[0]["id"]))
                    run.info(f"[{cfg.label(key)}] EDA-Postfach abgerufen")
                except Exception as ex:
                    f.add("warn", "EDA-Postfach konnte nicht abgerufen werden", str(ex))

            st, ws = api.get("eda/worker-status")
            if uses_eda and st == 200 and isinstance(ws, dict):
                lp = _ts(ws.get("last_poll_at"))
                if not lp:
                    f.add("warn", "EDA-Worker hat noch nie abgerufen", "läuft eegabrechnung mit --profile eda?")
                else:
                    age_h = (datetime.now(timezone.utc) - lp).total_seconds() / 3600
                    if age_h > c.eda_worker_max_age_hours:
                        f.add("fail", "EDA-Worker ruft nicht mehr ab",
                              f"letzter Abruf vor {age_h:.0f} h ({ws.get('transport_mode') or '?'})")
                    else:
                        f.add("ok", "EDA-Worker aktiv", f"letzter Abruf vor {age_h * 60:.0f} min")
                if ws.get("last_error"):
                    f.add("warn", "EDA-Worker meldet Fehler", ws["last_error"][:300])

            for e in eegs:
                ctx = check_eeg(c, api, e, f, ref)
                if c.members_check and action in (None, "members"):
                    try:
                        members += check_members(api, e, f, ref)
                    except Exception as ex:
                        f.add("warn", "Mitglieder nicht prüfbar", str(ex), e)
                if do_request and e.get("eda_marktpartner_id") and ctx.get("ranges"):
                    request_missing(c, api, e, ctx["ranges"], f, ref, budget)
                b = ctx.get("billing")
                if do_draft and b and not b["runs"] and not b["incomplete_zp"]:
                    if action == "billing_draft" or not e.get("auto_billing_enabled"):
                        billing_draft(api, e, b, f)
    except Exception as ex:
        f.add("fail", "eegabrechnung nicht erreichbar", str(ex))
    return members, len(eegs)


def _host_checks(cfg: AppConfig, key: str, f: Findings):
    inst = cfg.instances[key]
    if inst.host_access == "none":
        return
    try:
        h = host_health(inst)
        try:
            from .. import inventory
            inventory.save(key, h)
        except Exception:
            pass
        bad = [c for c in h["containers"] if c["state"] != "running"
               and not c["name"].endswith(("-demo-reset-1", "-test-1"))]
        if not h["containers"]:
            f.add("warn", "Keine Container gefunden", f"Compose-Projekt {h.get('project')}")
        elif bad:
            f.add("fail", "Container läuft nicht", ", ".join(f"{c['name']} ({c['status']})" for c in bad))
        else:
            f.add("ok", "Alle Container laufen", f"{len(h['containers'])} Container")
        for name in inst.compose.extra_containers:
            st = h.get("extra", {}).get(name)
            if st is None:
                f.add("warn", f"Zusatz-Container {name} nicht gefunden")
            elif st != "running":
                f.add("warn", f"Zusatz-Container {name} läuft nicht", st)
        seen = set()
        for d in h["disks"]:
            if d["mount"] in seen:
                continue
            seen.add(d["mount"])
            st = "fail" if d["used_percent"] >= 95 else ("warn" if d["used_percent"] >= cfg.checks.disk_warn_percent else "ok")
            f.add(st, f"Speicherplatz {d['mount']}", f"{d['used_percent']} % belegt, {d['free_gb']} GB frei")
    except Exception as ex:
        f.add("warn", "Host nicht prüfbar", str(ex))


def _appliance_checks(cfg: AppConfig, f: Findings):
    c = cfg.checks
    now = datetime.now(timezone.utc)
    for kind, label, enabled in (("backup", "Backup", cfg.backup.enabled),
                                 ("replication", "Replikation", cfg.replication.enabled),
                                 ("website", "Website-Sicherung", cfg.websites.enabled and bool(cfg.websites.sites))):
        if not enabled:
            continue
        r = last_run(kind)
        if not r:
            f.add("warn", f"{label} noch nie gelaufen")
            continue
        t = _ts(r["started_at"])
        age = (now - t).total_seconds() / 3600 if t else 0
        if r["status"] == "failed":
            f.add("fail", f"Letztes {label} fehlgeschlagen", f"#{r['id']} vor {age:.0f} h")
        elif kind == "backup" and age > c.backup_max_age_hours:
            f.add("warn", f"Letztes {label} zu alt", f"vor {age:.0f} h")
        else:
            f.add("ok", f"{label} in Ordnung", f"zuletzt vor {age:.0f} h ({r['status']})")
    if cfg.replication.enabled:
        for tk in dict.fromkeys(j.target for j in cfg.replication.jobs):
            t = cfg.instances[tk]
            try:
                with api_endpoint(t) as url, EegApi(url, t.api) as api:
                    n = len(api.list_eegs())
                f.add("ok", f"Standby {cfg.label(tk)} erreichbar", f"{n} Energiegemeinschaft(en)")
            except Exception as ex:
                f.add("fail", f"Standby {cfg.label(tk)} nicht erreichbar", str(ex))
