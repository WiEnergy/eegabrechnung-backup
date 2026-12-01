"""Mehrere Produktiv-Instanzen, Mitglieder-Auswertung, zusätzliche Container."""
import json
from datetime import date, datetime, timedelta, timezone

import yaml

import test_e2e as T
from mock_eeg import make_app, seed

from app import config as C
from app import state

PROD2 = make_app()
P2_URL = T._serve(PROD2)
E3 = seed(PROD2, "EEG Schwarzlackenau", members=3, readings=50, gid="RC100000000003")


def _cfg(extra=True):
    d = yaml.safe_load(T.cfg_text())
    d["instances"]["prod2"] = {"label": "Mandant B", "api": {"url": P2_URL, "email": "backup@test"}}
    d["instances"]["standby"]["role"] = "standby"
    d["backup"]["sources"] = ["primary", "prod2"]
    d["replication"] = {"enabled": True, "jobs": [{"source": "primary", "target": "standby"},
                                                  {"source": "prod2", "target": "standby"}],
                        "max_upload_mb": 100}
    if extra:
        d["instances"]["primary"]["compose"]["extra_containers"] = ["wienergy-prognose", "prognose-db"]
    return d


def setup_module():
    import os
    os.environ["PROD2_API_PASSWORD"] = "pw"
    C.save_config_dict(_cfg())


def teardown_module():
    C.save_config_text(T.cfg_text())


def test_migration_of_old_single_source_config():
    old = {"instances": {"primary": {"api": {"email": "a"}}, "standby": {"api": {"email": "b", "url": "http://x:1"}}},
           "backup": {"source": "primary"}, "replication": {"enabled": True, "source": "primary", "target": "standby"},
           "checks": {"instance": "primary"}}
    cfg = C.config_from_dict(old)
    assert cfg.backup_sources == ["primary"] and cfg.check_instances == ["primary"]
    assert [(j.source, j.target) for j in cfg.replication.jobs] == [("primary", "standby")]
    assert cfg.instances["standby"].role == "standby"


def test_backup_two_sources_and_extra_containers():
    from app.jobs.backup import BACKUP_DIR, run_backup
    run = run_backup(C.load_config())
    r = state.get_run(run.id)
    probs = [l["msg"] for l in r["logs"] if l["level"] != "INFO"]
    # Mandant B hat keinen Host-Zugriff -> nur API-Export, als Hinweis vermerkt
    assert r["status"] == "warning" and probs == ["[Mandant B] Datenbank-/Datei-/Konfigurationsbackup übersprungen: "
                                                  "kein Host-Zugriff eingestellt"], probs
    m = json.loads((BACKUP_DIR / run.summary["name"] / "manifest.json").read_text())
    assert set(m["sources"]) == {"primary", "prod2"}
    ex = [i for i in m["items"] if i["kind"] == "eeg_export"]
    assert {i["source"] for i in ex} == {"primary", "prod2"} and len(ex) == 3
    assert any(i["file"].startswith("prod2/eeg/EEG-Schwarzlackenau__") for i in ex)
    kinds = {(i["kind"], i.get("container")) for i in m["items"]}
    assert ("extra_inspect", "wienergy-prognose") in kinds
    assert ("extra_volume", "wienergy-prognose") in kinds
    assert ("extra_config", "wienergy-prognose") in kinds
    assert ("extra_database", "prognose-db") in kinds
    # Postgres-Datenverzeichnis des Zusatz-Containers wird nicht als Datei kopiert (dafür gibt es den Dump)
    assert not any(i.get("volume") == "prognose_pg" for i in m["items"])
    # schreibgeschützte Konfigurationsdatei ebenso nicht
    assert not any(i.get("volume", "").endswith("config.toml") for i in m["items"])
    # Wiederherstellen findet Exporte auch im Unterordner der Quelle
    from app.jobs.backup import find_export
    assert find_export(run.summary["name"], E3).parent.parent.name == "prod2"


def test_replication_two_jobs():
    from app.jobs.replicate import run_replication
    run = run_replication(C.load_config())
    assert run.summary["failed"] == 0 and run.summary["ok"] == 3, state.get_run(run.id)["logs"]
    names = {d["eeg"]["name"] for d in T.STANDBY.state.eegs.values()}
    assert "EEG Schwarzlackenau" in names
    maps = state.list_mappings()
    assert {m["source_instance"] for m in maps} >= {"primary", "prod2"}


def test_checks_two_instances_and_members():
    from app.jobs.checks import run_checks
    t = date.today()
    mem = PROD2.state.eegs[E3]["members"]
    # Mitgliederliste wie in eegabrechnung (mit Zählpunkten und Anmeldestatus)
    PROD2.state.member_list = [
        {"name": "Anna Aktiv", "mitglieds_nr": "001", "status": "ACTIVE",
         "meter_points": [{"meter_id": "AT001", "registriert_seit": "2026-01-01T00:00:00Z"}]},
        {"name": "Bernd Freigabe", "mitglieds_nr": "002", "status": "ACTIVE",
         "meter_points": [{"meter_id": "AT002", "anmeldung_status": "first_confirmed"}]},
        {"name": "Clara Abgelehnt", "mitglieds_nr": "003", "status": "ACTIVE",
         "meter_points": [{"meter_id": "AT003", "anmeldung_status": "rejected"}]},
        {"name": "Dora Weg", "mitglieds_nr": "004", "status": "INACTIVE", "austritts_datum": "2026-06-30T00:00:00Z",
         "meter_points": [{"meter_id": "AT004", "abgemeldet_am": "2026-06-30T00:00:00Z"}]},
        {"name": "Emil Neu", "mitglieds_nr": "005", "status": "ACTIVE", "meter_points": [{"meter_id": "AT005"}]},
        {"name": "Fritz Zähler", "mitglieds_nr": "006", "status": "ACTIVE",
         "meter_points": [{"meter_id": "AT006", "anmeldung_status": "rejected"}]},
    ]
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    PROD2.state.ops[E3] = {"errors": [], "runs": [], "gaps": [], "missing": [],
                           "coverage": [{"date": (t - timedelta(days=1)).isoformat() + "T00:00:00Z", "count": 96}]}
    PROD2.state.ops[E3].update(processes=[
        {"process_type": "EC_REQ_ONL", "zaehlpunkt": "AT002", "status": "first_confirmed", "response_codes": ["99"],
         "initiated_at": old, "portal_approval_url": "https://portal.netz.at/freigabe/xyz"},
        {"process_type": "EC_REQ_ONL", "zaehlpunkt": "AT003", "status": "rejected", "response_codes": ["172"],
         "initiated_at": old},
        {"process_type": "EC_REQ_ONL", "zaehlpunkt": "AT006", "status": "rejected", "response_codes": ["158"],
         "initiated_at": old}])
    run = run_checks(C.load_config())
    rows = {r["member"]: r for r in run.summary["members"] if r["instance"] == "prod2"}
    assert "Anna Aktiv" not in rows
    assert rows["Bernd Freigabe"]["category"] == "datenfreigabe" and rows["Bernd Freigabe"]["severity"] == "warn"
    assert rows["Bernd Freigabe"]["link"].startswith("https://portal")
    assert rows["Clara Abgelehnt"]["category"] == "freigabe_abgelehnt" and "Datenfreigabe abgelehnt" in rows["Clara Abgelehnt"]["reason"]
    assert rows["Dora Weg"]["category"] == "inaktiv"
    assert rows["Emil Neu"]["category"] == "nicht_angemeldet"
    assert rows["Fritz Zähler"]["category"] == "abgelehnt" and "nicht teilnahmeberechtigt" in rows["Fritz Zähler"]["reason"]
    insts = {f.get("instance") for f in run.summary["findings"]}
    assert {"primary", "prod2"} <= insts
    assert any(f["title"] == "Mitglieder & Zählpunkte mit Handlungsbedarf" and f["instance"] == "prod2"
               for f in run.summary["findings"])
    assert any(f["title"].startswith("Standby") and "erreichbar" in f["title"] for f in run.summary["findings"])


def test_pages_members_discover_diagram():
    from fastapi.testclient import TestClient
    import app.web as W
    W.UI_PASSWORD = "x"
    a = ("admin", "x")
    with TestClient(W.app) as c:
        page = c.get("/members", auth=a).text
        assert "Bernd Freigabe" in page and "Datenfreigabe ausständig" in page and "Mandant B" in page
        assert c.get("/members?cat=inaktiv", auth=a).text.count("Dora Weg") == 1
        assert "Bernd Freigabe" not in c.get("/members?cat=inaktiv", auth=a).text
        csv = c.get("/members.csv", auth=a)
        assert "Clara Abgelehnt" in csv.text and csv.headers["content-type"].startswith("text/csv")
        inst = C.load_config().instances["primary"].model_dump(mode="json")
        r = c.post("/config/discover", json={"instance": inst}, auth=a).json()
        assert r["ok"] and r["eegabrechnung"]["project"] == "app"
        names = [x["name"] for x in r["containers"]]
        assert names == ["portainer", "prognose-db", "wienergy-prognose"] or set(names) == {"portainer", "prognose-db", "wienergy-prognose"}
        assert next(x for x in r["containers"] if x["name"] == "prognose-db")["database"] == "postgres"
        home = c.get("/", auth=a).text
        assert "Mandant B" in home and "Standby" in home and "wienergy-prognose" in home


def test_diagram_containers():
    from app.config import config_from_dict
    from app.diagram import build_svg
    cfg = config_from_dict({"instances": {"primary": {"label": "Prod", "role": "production",
                                                       "api": {"url": "http://x", "email": "a@b"}, "host_access": "local",
                                                       "compose": {"extra_containers": ["wordpress", "fehlt-1"]}}}})
    inv = {"primary": {"project": "app",
                       "containers": [{"name": "eegabrechnung-api", "state": "running"},
                                      {"name": "eegabrechnung-postgres", "state": "exited"}],
                       "others": [{"name": "wordpress", "state": "running", "backup": True},
                                  {"name": "traefik", "state": "running", "backup": False}]}}
    svg = build_svg(cfg, {}, inv)
    for t in ("eegabrechnung-api", "eegabrechnung-postgres", "wordpress", "fehlt-1", "+ Backup",
              "+ 1 weitere Container"):
        assert t in svg, t
    assert "traefik" not in svg
    # ohne Inventar: Hinweis
    assert "nächsten Prüfung" in build_svg(cfg, {}, {})


def test_host_restore_database_volumes_container(tmp_path, monkeypatch):
    """Wiederherstellung über die Weboberfläche: vorher Sicherheitskopie, eegabrechnung wird
    angehalten und wieder gestartet, Datenbank wird umbenannt statt überschrieben."""
    from app.jobs.backup import list_local, run_backup
    from app.jobs.hostrestore import SAFETY_DIR, list_safety, run_host_restore
    log = tmp_path / "docker.log"
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    cfg = C.load_config()
    b = run_backup(cfg)
    name = b.summary["name"]
    items = next(x for x in list_local() if x["name"] == name)["items"]
    files = [i["file"] for i in items if i["source"] == "primary" and i["kind"] in
             ("database", "volume", "app_config", "extra_volume", "extra_config", "extra_database")]
    assert any(i["kind"] == "database" for i in items)
    run = run_host_restore(cfg, name, files, "primary")
    r = state.get_run(run.id)
    msgs = [l["msg"] for l in r["logs"]]
    assert r["status"] in ("ok", "warning"), [l for l in r["logs"] if l["level"] != "INFO"]
    calls = log.read_text().splitlines()
    i_stop = next(i for i, c in enumerate(calls) if c.startswith("stop ") and "api" in c)
    i_rest = next(i for i, c in enumerate(calls) if "pg_restore" in c)
    i_start = next(i for i, c in enumerate(calls) if c.startswith("start ") and "api" in c)
    assert i_stop < i_rest < i_start
    assert "app-eegabrechnung-postgres-1" not in calls[i_stop]
    # Sicherheitskopie vor dem Einspielen, Datenbank umbenannt
    i_safe = next(i for i, c in enumerate(calls) if "pg_dump " in c and "-Fc" in c and i > len(calls) - 60)
    assert any("RENAME TO" in c for c in calls) and i_safe < i_rest
    s = list_safety()[0]
    assert s["backup"] == name and any(f["file"] == "eegabrechnung.dump" for f in s["files"])
    assert any("extra/" in f["file"] for f in s["files"])
    assert any("wieder gestartet" in m for m in msgs)
    # Web: Seite mit Links, Bestätigung nötig
    from fastapi.testclient import TestClient
    import app.web as W
    W.UI_PASSWORD = "x"
    a = ("admin", "x")
    with TestClient(W.app) as c:
        page = c.get("/backups", auth=a).text
        assert "Alles wiederherstellen" in page and "Container wiederherstellen" in page and "Sicherheitskopien" in page
        resp = c.post("/restore/host", auth=a, data={"backup_name": name, "files": files[:1], "instance": "primary",
                                                     "confirm": "nein"}, follow_redirects=False)
        assert "abgebrochen" in resp.headers["location"]
        f = s["files"][0]["file"]
        assert c.get(f"/safety/{s['name']}/{f}", auth=a).status_code == 200
        assert c.get(f"/safety/{s['name']}/..%2F..%2Fconfig.yaml", auth=a).status_code == 404
