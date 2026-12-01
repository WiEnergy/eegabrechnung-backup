"""End-to-End-Tests gegen zwei Mock-Instanzen von eegabrechnung."""
import gzip
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Ausführbar-Bit geht beim Hochladen über die GitHub-Weboberfläche verloren
for _f in (ROOT / "tests/fakebin").iterdir():
    _f.chmod(0o755)
TMP = Path(tempfile.mkdtemp(prefix="eegbk-"))
os.environ["DATA_DIR"] = str(TMP / "data")
os.environ["RCLONE_BIN"] = str(ROOT / "tests/fakebin/rclone")
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import uvicorn  # noqa: E402

from mock_eeg import make_app, seed  # noqa: E402


def _serve(app):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


PRIMARY = make_app()
STANDBY = make_app()
P_URL, S_URL = _serve(PRIMARY), _serve(STANDBY)
# eegabrechnung-Verzeichnis auf einem anderen Dateisystem als die Sicherungen
COMPOSE = Path(tempfile.mkdtemp(prefix="srv-eeg-", dir="/dev/shm"))
(COMPOSE / ".env").write_text("JWT_SECRET=x\nCREDENTIAL_ENCRYPTION_KEY=y\n")
(COMPOSE / "docker-compose.yaml").write_text("services: {}\n")
os.environ["FAKE_COMPOSE_DIR"] = str(COMPOSE)  # Fake-docker meldet dieses Verzeichnis als Compose-Verzeichnis

E1 = seed(PRIMARY, "EEG Heiligenstadt", members=4, readings=6000)  # > 1 MB -> "zu groß" bei max_upload_mb 1
E2 = seed(PRIMARY, "EEG WiEnergy Süd", members=2, readings=20, gid="RC100000000002")


def cfg_text(**over):
    remote = TMP / "remote"
    c = {
        "instances": {
            "primary": {"label": "Prod", "api": {"url": P_URL, "email": "backup@test"},
                        "host_access": "local",
                        "compose": {"docker": str(ROOT / "tests/fakebin/docker"),
                                            "dir": "/srv/veraltet"}},  # Docker-Angabe muss gewinnen
            "standby": {"api": {"url": S_URL, "email": "backup@test"}},
        },
        "backup": {"source": "primary",
                   "retention": {"keep_last": 1, "daily": 1, "weekly": 0, "monthly": 0},
                   "targets": [{"name": "nas", "type": "local", "path": str(remote)},
                               {"name": "enc", "type": "local", "path": str(TMP / "remote-enc"),
                                "encrypt": True}]},
        "replication": {"enabled": True, "source": "primary", "target": "standby",
                        "max_upload_mb": 1, "oversize": "without_readings"},
    }
    c.update(over)
    import yaml
    return yaml.safe_dump(c, allow_unicode=True)


os.environ.update(PRIMARY_API_PASSWORD="pw", STANDBY_API_PASSWORD="pw", BACKUP_ENCRYPT_PASSWORD="geheim",
                  WEBSITE_WIENERGY_PASSWORD="pw")
from app import config as C  # noqa: E402
from app import state  # noqa: E402

C.save_config_text(cfg_text())


def test_config_validation():
    with pytest.raises(Exception):
        C.parse_config(cfg_text(replication={"enabled": True, "source": "primary", "target": "primary"}))
    bad = cfg_text().replace("type: local", "type: ftp", 1)
    with pytest.raises(Exception):
        C.parse_config(bad)
    cfg = C.load_config()
    assert cfg.instances["primary"].api.password == "pw"  # aus PRIMARY_API_PASSWORD
    assert "password" not in C.CONFIG_PATH.read_text()
    # Passwörter in einer alten Konfiguration werden verworfen, nicht gespeichert
    import yaml as _y
    d = _y.safe_load(cfg_text())
    d["instances"]["primary"]["api"]["password"] = "klartext"
    C.save_config_text(_y.safe_dump(d))
    assert "klartext" not in C.CONFIG_PATH.read_text()
    assert C.load_config().instances["primary"].api.password == "pw"
    sec = {x["var"]: x["set"] for x in C.load_config().secrets()}
    assert sec["PRIMARY_API_PASSWORD"] and sec["BACKUP_ENCRYPT_PASSWORD"]
    C.save_config_text(cfg_text())


def test_backup_full():
    from app.jobs.backup import BACKUP_DIR, run_backup
    run = run_backup(C.load_config())
    r = state.get_run(run.id)
    assert r["status"] == "ok", r["logs"]
    d = BACKUP_DIR / run.summary["name"]
    m = json.loads((d / "manifest.json").read_text())
    kinds = sorted(i["kind"] for i in m["items"])
    assert kinds.count("eeg_export") == 2
    assert "database" in kinds and "app_config" in kinds
    vols = [i["volume"] for i in m["items"] if i["kind"] == "volume"]
    assert sorted(vols) == ["/srv/eegabrechnung/data/documents", "app_eegabrechnung_invoice_data"], vols
    assert m["instances"]["primary"]["compose"]["dir"] == str(COMPOSE) and m["instances"]["primary"]["compose"]["project"] == "app"
    assert any(i["file"] == "primary/files/pfad_srv_eegabrechnung_data_documents.tar.gz" for i in m["items"])
    cfgtar = next(i for i in m["items"] if i["kind"] == "app_config")
    import tarfile
    assert ".env" in tarfile.open(d / cfgtar["file"]).getnames()
    ex = next(i for i in m["items"] if i.get("eeg_id") == E1)
    assert ex["counts"]["members"] == 4 and ex["counts"]["readings"] == 6000
    doc = json.loads(gzip.open(d / ex["file"]).read())
    assert doc["version"] == "1" and len(doc["readings"]) == 6000
    assert (TMP / "remote" / d.name / "manifest.json").exists()
    assert (TMP / "remote-enc" / d.name / "manifest.json").exists()


def test_retention_prunes_local_and_remote():
    from app.jobs.backup import BACKUP_DIR, run_backup
    time.sleep(1.1)
    run = run_backup(C.load_config())
    assert run.status == "ok"
    local = [p.name for p in BACKUP_DIR.iterdir() if not p.name.startswith(".")]
    assert local == [run.summary["name"]]
    assert sorted(os.listdir(TMP / "remote")) == [run.summary["name"]]


def test_replication_creates_and_verifies():
    from app.jobs.replicate import run_replication
    run = run_replication(C.load_config())
    r = state.get_run(run.id)
    assert r["status"] == "warning", r["logs"]  # E1 zu groß -> ohne Messwerte
    assert run.summary["ok"] == 2
    tgt = {d["eeg"]["name"]: d for d in STANDBY.state.eegs.values()}
    assert set(tgt) == {"EEG Heiligenstadt", "EEG WiEnergy Süd"}
    assert len(tgt["EEG WiEnergy Süd"]["readings"]) == 20
    assert len(tgt["EEG Heiligenstadt"]["readings"]) == 0
    assert len(tgt["EEG Heiligenstadt"]["members"]) == 4
    # Auto-Abrechnung wird beim Anlegen nicht mitgegeben
    creates = [c[1] for c in STANDBY.state.calls if c[0] == "create"]
    assert all("auto_billing_enabled" not in c for c in creates)
    maps = state.list_mappings()
    assert len(maps) == 2 and all(m["last_status"] == "ok" for m in maps)


def test_replication_second_run_reuses_mapping_and_updates():
    from app.jobs.replicate import run_replication
    PRIMARY.state.eegs[E2]["members"].append({"id": "new", "eeg_id": E2, "name1": "Neu"})
    n_before = len(STANDBY.state.eegs)
    run = run_replication(C.load_config())
    assert run.summary["ok"] == 2
    assert len(STANDBY.state.eegs) == n_before  # nichts doppelt angelegt
    tgt = next(d for d in STANDBY.state.eegs.values() if d["eeg"]["name"] == "EEG WiEnergy Süd")
    assert len(tgt["members"]) == 3


def test_replication_oversize_fail():
    from app.jobs.replicate import run_replication
    C.save_config_text(cfg_text(replication={"enabled": True, "source": "primary", "target": "standby",
                                             "max_upload_mb": 1, "oversize": "fail"}))
    run = run_replication(C.load_config())
    assert run.status == "failed" and run.summary["failed"] == 1 and run.summary["ok"] == 1
    C.save_config_text(cfg_text())


def test_replication_wrong_password():
    from app.jobs.replicate import run_replication
    os.environ["STANDBY_API_PASSWORD"] = "falsch"
    try:
        run = run_replication(C.load_config())
    finally:
        os.environ["STANDBY_API_PASSWORD"] = "pw"
    r = state.get_run(run.id)
    assert r["status"] == "failed" and any("Login" in l["msg"] for l in r["logs"])


def test_restore_from_backup_into_new_eeg():
    from app.jobs.backup import list_local
    from app.jobs.replicate import run_restore
    b = list_local()[0]
    run = run_restore(C.load_config(), b["name"], E1, "standby", None, True)
    r = state.get_run(run.id)
    assert r["status"] == "ok", r["logs"]
    tid = run.summary["target_eeg_id"]
    assert len(STANDBY.state.eegs[tid]["readings"]) == 6000


def test_web_ui():
    from fastapi.testclient import TestClient
    import app.web as W
    W.UI_PASSWORD = "x"
    with TestClient(W.app) as c:
        assert c.get("/").status_code == 401
        a = ("admin", "x")
        for p in ("/", "/backups", "/config", "/runs/1", "/health"):
            assert c.get(p, auth=a).status_code == 200, p
        # Expertenansicht (YAML)
        r = c.post("/config/yaml", data={"text": "instances: kaputt"}, auth=a)
        assert "Konfiguration" in r.text and "alert" in r.text
        assert C.load_config().instances["primary"]  # alte Konfig unverändert
        # Formular (JSON): ungültig -> Fehlerliste auf Deutsch, nichts gespeichert
        before = C.CONFIG_PATH.read_text()
        bad = C.load_config().model_dump(mode="json", exclude_none=True)
        bad["backup"]["schedule"] = "jeden Tag"
        r = c.post("/config", json=bad, auth=a)
        assert r.status_code == 400 and "Zeitplan" in r.json()["errors"][0]
        assert C.CONFIG_PATH.read_text() == before
        # gültig, mit eingeschmuggeltem Passwort -> gespeichert ohne Passwort
        good = C.load_config().model_dump(mode="json", exclude_none=True)
        good["backup"]["schedule"] = "30 1 * * 0"
        good["instances"]["primary"]["api"]["password"] = "geheim123"
        r = c.post("/config", json=good, auth=a)
        assert r.json()["ok"], r.text
        assert "geheim123" not in C.CONFIG_PATH.read_text() and C.load_config().backup.schedule == "30 1 * * 0"
        assert any(x["var"] == "PRIMARY_API_PASSWORD" and x["set"] for x in r.json()["secrets"])
        page = c.get("/config", auth=a).text
        assert "PRIMARY_API_PASSWORD" in page and "geheim" not in page
        C.save_config_text(cfg_text())
        r = c.post("/test", auth=a)
        assert r.status_code == 200 and "Login ok" in r.text and "erreichbar" in r.text
        b = W.list_local()[0]
        f = b["items"][0]["file"]
        assert c.get(f"/backups/{b['name']}/{f}", auth=a).status_code == 200
        assert c.get(f"/backups/{b['name']}/../../state.db", auth=a).status_code == 404


def test_same_filesystem_warning():
    from app.hostops import same_filesystem_warning
    cfg = C.load_config()
    inst = cfg.instances["primary"]
    assert same_filesystem_warning(inst) is None
    same = inst.model_copy(update={"compose": inst.compose.model_copy(update={"dir": str(TMP)})})
    assert "demselben Dateisystem" in same_filesystem_warning(same)
