"""Prüfungen und Routineaufgaben gegen die Mock-API."""
from datetime import date, timedelta

import test_e2e as T  # setzt DATA_DIR, Mock-Instanzen und Konfiguration

from app import config as C
from app import state
from app.jobs import checks as K


def test_previous_period():
    assert K.previous_period("monthly", date(2026, 12, 1)) == (date(2026, 11, 1), date(2026, 11, 30))
    assert K.previous_period("monthly", date(2026, 1, 15)) == (date(2025, 12, 1), date(2025, 12, 31))
    assert K.previous_period("quarterly", date(2026, 5, 3)) == (date(2026, 1, 1), date(2026, 3, 31))
    assert K.previous_period("semiannual", date(2026, 7, 1)) == (date(2026, 1, 1), date(2026, 6, 30))
    assert K.previous_period("annual", date(2026, 3, 1)) == (date(2025, 1, 1), date(2025, 12, 31))
    assert K.chunks(date(2026, 1, 1), date(2026, 1, 16), 7) == [
        (date(2026, 1, 1), date(2026, 1, 7)), (date(2026, 1, 8), date(2026, 1, 14)), (date(2026, 1, 15), date(2026, 1, 16))]


def _setup():
    t = K.today()
    ps, _ = K.previous_period("monthly", t)
    o1 = T.PRIMARY.state.ops.setdefault(T.E1, {})
    o1.update(errors=[], processes=[], runs=[], gaps=[],
              coverage=[{"date": (t - timedelta(days=i)).isoformat() + "T00:00:00Z", "count": 96} for i in range(1, 40)],
              missing=[{"zaehlpunkt": "AT0000000000000000000000000000001", "member_name": "M1", "in_flight": False,
                        "missing_ranges": [{"from": (ps + timedelta(days=2)).isoformat(),
                                            "to": (ps + timedelta(days=17)).isoformat(), "category": "no_data"}]}])
    o2 = T.PRIMARY.state.ops.setdefault(T.E2, {})
    o2.update(missing=[], runs=[], gaps=[],
              coverage=[{"date": (t - timedelta(days=10)).isoformat() + "T00:00:00Z", "count": 96}],
              errors=[{"id": "e1", "created_at": (t - timedelta(days=2)).isoformat() + "T08:00:00Z"}],
              processes=[{"process_type": "EC_REQ_ONL", "status": "rejected", "zaehlpunkt": "AT0099",
                          "created_at": (t - timedelta(days=3)).isoformat() + "T08:00:00Z"}])
    return ps


def _f(run, eeg, title_part):
    return [f for f in run.summary["findings"] if f["eeg"] == eeg and title_part in f["title"]]


def test_checks_findings():
    _setup()
    T.PRIMARY.state.calls.clear()
    run = K.run_checks(C.load_config())
    r = state.get_run(run.id)
    assert r["status"] == "warning", r["logs"]
    assert ("poll", T.E1) in T.PRIMARY.state.calls or any(c[0] == "poll" for c in T.PRIMARY.state.calls)
    assert _f(run, None, "EDA-Worker aktiv")
    assert _f(run, "EEG Heiligenstadt", "Fehlende Messdaten")[0]["action"]["action"] == "request_missing"
    assert "noch nicht möglich" in _f(run, "EEG Heiligenstadt", "Abrechnung")[0]["title"]
    assert _f(run, "EEG WiEnergy Süd", "nicht aktuell")
    assert _f(run, "EEG WiEnergy Süd", "Verarbeitungsfehler") and _f(run, "EEG WiEnergy Süd", "abgelehnt")
    bill = _f(run, "EEG WiEnergy Süd", "Abrechnung")[0]
    assert "möglich" in bill["title"] and bill["action"]["action"] == "billing_draft"
    assert _f(run, None, "Alle Container laufen")
    # nichts Schreibendes ohne Freigabe
    assert not any(c[0] in ("cr_req_pt", "billing") for c in T.PRIMARY.state.calls)


def test_request_missing_with_chunks_and_cooldown():
    ps = _setup()
    T.PRIMARY.state.calls.clear()
    run = K.run_checks(C.load_config(), action="request_missing", action_eeg=T.E1)
    reqs = [c for c in T.PRIMARY.state.calls if c[0] == "cr_req_pt"]
    assert [(c[3], c[4]) for c in reqs] == [
        ((ps + timedelta(days=2)).isoformat(), (ps + timedelta(days=8)).isoformat()),
        ((ps + timedelta(days=9)).isoformat(), (ps + timedelta(days=15)).isoformat()),
        ((ps + timedelta(days=16)).isoformat(), (ps + timedelta(days=17)).isoformat())]
    assert _f(run, "EEG Heiligenstadt", "angefordert")
    # zweiter Lauf: Sperrfrist -> keine neue Anforderung
    T.PRIMARY.state.calls.clear()
    run = K.run_checks(C.load_config(), action="request_missing", action_eeg=T.E1)
    assert not [c for c in T.PRIMARY.state.calls if c[0] == "cr_req_pt"]
    assert _f(run, "EEG Heiligenstadt", "Keine neue Anforderung")


def test_billing_draft_action():
    ps = _setup()
    T.PRIMARY.state.calls.clear()
    run = K.run_checks(C.load_config(), action="billing_draft", action_eeg=T.E2)
    bills = [c for c in T.PRIMARY.state.calls if c[0] == "billing"]
    assert len(bills) == 1 and bills[0][2]["period_start"] == ps.isoformat() and bills[0][2]["preview"] is False
    assert _f(run, "EEG WiEnergy Süd", "Abrechnungsentwurf")
    T.PRIMARY.state.ops[T.E2]["runs"] = T.PRIMARY.state.ops[T.E2]["runs"]  # Lauf bleibt bestehen
    run = K.run_checks(C.load_config(), action_eeg=T.E2)
    assert "erledigt" in _f(run, "EEG WiEnergy Süd", "Abrechnung")[0]["title"]


def test_checks_ui():
    from fastapi.testclient import TestClient
    import app.web as W
    W.UI_PASSWORD = "x"
    with TestClient(W.app) as c:
        r = c.get("/checks", auth=("admin", "x"))
        assert r.status_code == 200 and "Abrechnung" in r.text and "Fehlende Daten anfordern" in r.text


def test_overview_pages_menu_and_logo():
    import io
    from PIL import Image
    from fastapi.testclient import TestClient
    import app.web as W
    W.UI_PASSWORD = "x"
    a = ("admin", "x")
    with TestClient(W.app) as c:
        page = c.get("/", auth=a).text
        for s in ("Backup", "Replikation", "Website-Backup", "Prüfungen", "Verbindungstest", "<svg"):
            assert s in page, s
        assert "So ist alles verbunden" not in page
        # Menüreihenfolge entspricht den Blöcken
        nav = page[page.index("<nav>"):page.index("</nav>")]
        order = [nav.index(x) for x in ('href="/backups"', 'href="/replication"', 'href="/websites"',
                                        'href="/checks"', 'href="/connections"', 'href="/config"')]
        assert order == sorted(order)
        assert c.get("/replication", auth=a).status_code == 200
        assert "SSH-Schlüssel" in c.get("/connections", auth=a).text
        # Logo oben links hochladen und zurücksetzen; Fußzeile bleibt fest
        buf = io.BytesIO(); Image.new("RGB", (300, 100), "red").save(buf, "PNG")
        r = c.post("/config/logo", files={"logo": ("l.png", buf.getvalue(), "image/png")}, auth=a)
        assert r.json()["ok"]
        assert c.get("/brand/mark.png", auth=a).content[:4] == b"\x89PNG"
        assert c.post("/config/logo", data={"reset": "1"}, auth=a).json()["ok"]
        assert "office@eeg-wienergy.at" in page and "© " in page


def test_legacy_branding_fields_are_dropped():
    cfg = C.config_from_dict({"instances": {"primary": {"api": {"email": "a"}}},
                              "branding": {"name": "X", "email": "y", "copyright": "z", "website": "w"}})
    assert cfg.branding.name == "X"
