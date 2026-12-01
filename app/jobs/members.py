"""Auswertung der Mitglieder und Zählpunkte: wer ist inaktiv bzw. warum ist ein
Zählpunkt (noch) nicht aktiv – fehlende Datenfreigabe, Ablehnung durch den
Netzbetreiber, Anmeldung ausständig, kein Smart Meter, abgemeldet …"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Optional

# EDA-Antwortcodes (Auswahl, die für An-/Abmeldungen relevant ist)
CODES = {
    "56": "Zählpunkt nicht gefunden", "57": "Zählpunkt nicht versorgt",
    "69": "Anmeldung vorgemerkt", "70": "Anforderung akzeptiert", "71": "Nachweisdokument fehlt",
    "76": "ungültige Anforderungsdaten", "79": "Ablehnung aus anderem Grund", "86": "konkurrierende Prozesse",
    "89": "Zähler nicht erreichbar", "90": "kein Smart Meter", "99": "Meldung erhalten",
    "104": "falsche Energierichtung", "150": "Verteilmodell fehlt oder falsch",
    "154": "Teilnehmender nicht identifiziert", "155": "Viertelstundenauslesung nicht möglich",
    "156": "Zählpunkt bereits zugeordnet", "157": "Zählpunkt bereits einem Betreiber zugeordnet",
    "158": "Zählpunkt nicht teilnahmeberechtigt", "159": "Zählpunkt inaktiv bzw. noch kein Gerät eingebaut",
    "160": "Verteilmodell entspricht nicht der Vereinbarung", "162": "Zählpunkt keinem Betreiber zugeordnet",
    "165": "Summe der Zuordnungen über 100 %", "172": "Mitglied hat die Datenfreigabe abgelehnt",
    "173": "Mitglied hat auf die Datenfreigabe nicht reagiert (Zeit abgelaufen)", "175": "Zustimmung erteilt",
    "177": "keine Datenfreigabe vorhanden", "180": "Zustimmung (ConsentID) abgelaufen",
    "181": "Gemeinschafts-ID nicht vorhanden", "182": "noch kein fernauslesbarer Zähler eingebaut",
    "184": "Kunde hat optiert", "185": "Zählpunkt liegt nicht im Bereich der Gemeinschaft",
    "187": "ConsentID und Zählpunkt passen nicht zusammen", "188": "Teilnahmefaktor über 100 %",
    "189": "Zählpunkt der Gemeinschaft nicht zugeordnet", "196": "Teilnahme-Limit überschritten",
    "197": "Zählpunkt nimmt an keiner Gemeinschaft teil", "203": "Zustimmung wurde entzogen",
    "204": "keine stabile Kommunikation zum Zähler möglich", "207": "keine passende Anmeldung gefunden",
    "208": "Zählpunkt nimmt bereits an einer Gemeinschaft teil", "209": "keine Viertelstundenauslesung möglich",
}

# Kategorien: (Anzeige, Schwere)
CATEGORIES = {
    "inaktiv": ("Mitglied inaktiv", "info"),
    "nicht_aktiv": ("Mitglied noch nicht aktiv", "info"),
    "ohne_zp": ("ohne aktiven Zählpunkt", "warn"),
    "nicht_angemeldet": ("nicht angemeldet", "warn"),
    "datenfreigabe": ("Datenfreigabe ausständig", "warn"),
    "abgelehnt": ("vom Netzbetreiber abgelehnt", "warn"),
    "freigabe_abgelehnt": ("Datenfreigabe abgelehnt", "warn"),
    "kein_smartmeter": ("kein Smart Meter", "warn"),
    "in_bearbeitung": ("Anmeldung läuft", "info"),
    "aktiv_ab": ("aktiv ab Stichtag", "info"),
    "fehler": ("Anmeldung fehlerhaft", "warn"),
    "abgemeldet": ("abgemeldet", "info"),
}


def _ts(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _d(s: Optional[str]) -> str:
    t = _ts(s)
    return t.strftime("%d.%m.%Y") if t else ""


def code_text(codes: list) -> str:
    return "; ".join(f"{c} {CODES.get(str(c), '')}".strip() for c in codes or [])


def latest_registrations(procs: list[dict]) -> dict:
    """Neuester Anmeldeprozess (EC_REQ_ONL) je Zählpunkt."""
    out: dict = {}
    for p in procs or []:
        if p.get("process_type") != "EC_REQ_ONL" or not p.get("zaehlpunkt"):
            continue
        t = _ts(p.get("initiated_at") or p.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)
        cur = out.get(p["zaehlpunkt"])
        if cur is None or t > cur[0]:
            out[p["zaehlpunkt"]] = (t, p)
    return {k: v[1] for k, v in out.items()}


def classify(members: list[dict], procs: list[dict], today: date, approval_days: int = 14) -> list[dict]:
    """Liefert je auffälligem Mitglied/Zählpunkt eine Zeile mit Kategorie und Grund."""
    regs = latest_registrations(procs)
    rows: list[dict] = []
    now = datetime.now(timezone.utc)

    def row(m, cat, reason, zp="", since="", link="", severity=None):
        rows.append({"member": m.get("name") or f"{m.get('name1', '')} {m.get('name2', '')}".strip(),
                     "member_nr": m.get("mitglieds_nr", ""), "member_status": m.get("status", ""),
                     "zaehlpunkt": zp, "category": cat, "category_label": CATEGORIES[cat][0],
                     "severity": severity or CATEGORIES[cat][1], "reason": reason, "since": since, "link": link})

    for m in members or []:
        st = (m.get("status") or "").upper()
        mps = m.get("meter_points") or []
        if st == "INACTIVE":
            row(m, "inaktiv", "ausgetreten" + (f" am {_d(m.get('austritts_datum'))}" if m.get("austritts_datum") else ""),
                since=_d(m.get("austritts_datum")))
            continue
        if st in ("NEW", "REGISTERED"):
            row(m, "nicht_aktiv", f"Status {st}" + (f", Beitritt {_d(m.get('beitritts_datum'))}" if m.get("beitritts_datum") else ""))
        active = 0
        for mp in mps:
            zp = mp.get("meter_id") or mp.get("zaehlpunkt") or ""
            if mp.get("abgemeldet_am"):
                row(m, "abgemeldet", f"Zählpunkt abgemeldet am {_d(mp['abgemeldet_am'])}", zp, _d(mp["abgemeldet_am"]))
                continue
            if mp.get("registriert_seit"):
                reg = _ts(mp["registriert_seit"])
                if reg and reg > now:
                    row(m, "aktiv_ab", f"Teilnahme beginnt am {_d(mp['registriert_seit'])}", zp, _d(mp["registriert_seit"]))
                else:
                    active += 1
                continue
            p = regs.get(zp)
            status = (p or {}).get("status") or mp.get("anmeldung_status")
            codes = [str(c) for c in (p or {}).get("response_codes") or []]
            since = _d((p or {}).get("initiated_at") or (p or {}).get("created_at"))
            started = _ts((p or {}).get("initiated_at") or (p or {}).get("created_at"))
            deadline = _ts((p or {}).get("deadline_at"))
            overdue = " – Frist überschritten" if deadline and deadline < now else ""
            link = (p or {}).get("portal_approval_url") or ""
            if not status:
                row(m, "nicht_angemeldet", "keine Anmeldung an den Netzbetreiber gesendet", zp)
            elif "182" in codes or "90" in codes:
                row(m, "kein_smartmeter", "Netzbetreiber muss einen Smart Meter einbauen" + overdue, zp, since)
            elif status == "rejected" and any(c in codes for c in ("172", "173", "177", "203", "180")):
                row(m, "freigabe_abgelehnt", code_text(codes) or "Datenfreigabe abgelehnt", zp, since)
            elif status == "rejected":
                row(m, "abgelehnt", code_text(codes) or (p or {}).get("error_msg") or "ohne Angabe eines Grundes", zp, since)
            elif status == "error":
                row(m, "fehler", (p or {}).get("error_msg") or code_text(codes) or "Fehler beim Versand", zp, since)
            elif status in ("first_confirmed",) or "69" in codes or "99" in codes:
                old = started and (now - started) > timedelta(days=approval_days)
                row(m, "datenfreigabe", "Netzbetreiber hat die Anmeldung vorgemerkt – Mitglied muss die Datenfreigabe "
                    "im Portal des Netzbetreibers bestätigen" + overdue, zp, since, link,
                    severity="warn" if old or overdue else "info")
            elif status in ("confirmed", "completed"):
                vf = (p or {}).get("valid_from")
                if vf and _ts(vf) and _ts(vf) > now:
                    row(m, "aktiv_ab", f"bestätigt, Teilnahme ab {_d(vf)}", zp, _d(vf))
                else:
                    row(m, "in_bearbeitung", "bestätigt, Registrierung in eegabrechnung noch nicht übernommen "
                        "(Zählpunktliste abgleichen)", zp, since)
            else:
                row(m, "in_bearbeitung", f"Anmeldung {status}, Antwort des Netzbetreibers ausständig" + overdue, zp, since,
                    severity="warn" if overdue else "info")
        if st == "ACTIVE" and mps and active == 0 and not any(r["member_nr"] == m.get("mitglieds_nr") and
                                                              r["member"] == (m.get("name") or "") for r in rows):
            row(m, "ohne_zp", "aktives Mitglied ohne aktiven Zählpunkt")
        if st == "ACTIVE" and not mps:
            row(m, "ohne_zp", "aktives Mitglied ohne Zählpunkt")
    return rows
