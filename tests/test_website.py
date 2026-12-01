"""Tests der Website-Sicherung (FTP-Server wird durch ein Verzeichnis nachgebildet)."""
import os
import time
from pathlib import Path

import pytest
import yaml

import test_e2e as T  # setzt DATA_DIR, Mock-Instanzen und Basiskonfiguration

from app import config as C
from app import state

REMOTE = T.TMP / "ftp"
os.environ["FAKE_REMOTE_ROOT"] = str(REMOTE)
WEB = REMOTE / "web.example.at" / "htdocs"


def _write(rel, text):
    p = WEB / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def setup_module():
    _write("index.html", "<h1>WiEnergy</h1>")
    _write("prognose/data.json", '{"kw": 1}')
    _write("img/logo.svg", "<svg/>")
    _write("cache/tmp.bin", "x" * 100)
    for i in range(10):
        _write(f"news/artikel{i}.html", f"Artikel {i}")
    c = yaml.safe_load(T.cfg_text())
    c["websites"] = {"enabled": True, "retention": {"keep_last": 5, "daily": 7, "weekly": 0, "monthly": 0},
                     "upload_to_targets": True,
                     "sites": [{"name": "wienergy", "label": "eeg-wienergy.at", "protocol": "ftps",
                                "host": "web.example.at", "user": "web", "password": "pw", "path": "/htdocs",
                                "exclude": ["cache/**"]}]}
    C.save_config_text(yaml.safe_dump(c, allow_unicode=True))


def _backup():
    from app.jobs.website import run_website_backup
    time.sleep(1.05)  # Standnamen sind sekundengenau
    return run_website_backup(C.load_config())


def test_first_snapshot_and_upload():
    from app.jobs.website import SITES_DIR, list_snapshots
    run = _backup()
    r = state.get_run(run.id)
    assert r["status"] == "ok", r["logs"]
    snaps = list_snapshots("wienergy")
    assert len(snaps) == 1 and snaps[0]["files"] == 13 and snaps[0]["new"] == 13
    d = SITES_DIR / "wienergy" / snaps[0]["name"]
    assert (d / "prognose/data.json").read_text() == '{"kw": 1}'
    assert not (d / "cache").exists()
    assert (T.TMP / "remote" / "websites" / "wienergy" / snaps[0]["name"] / "index.html").exists()


def test_second_snapshot_uses_hardlinks():
    from app.jobs.website import SITES_DIR, list_snapshots
    _write("prognose/data.json", '{"kw": 2}')
    _write("neu.html", "neu")
    (WEB / "news/artikel0.html").unlink()
    run = _backup()
    assert run.status == "ok", state.get_run(run.id)["logs"]
    new, old = list_snapshots("wienergy")[:2]
    assert (new["new"], new["changed"], new["deleted"]) == (1, 1, 1)
    a, b = SITES_DIR / "wienergy" / old["name"], SITES_DIR / "wienergy" / new["name"]
    assert (a / "index.html").stat().st_ino == (b / "index.html").stat().st_ino   # unverändert: Hardlink
    assert (a / "prognose/data.json").read_text() == '{"kw": 1}'                  # alter Stand unberührt
    assert (b / "prognose/data.json").read_text() == '{"kw": 2}'
    assert (a / "news/artikel0.html").exists() and not (b / "news/artikel0.html").exists()


def test_emptied_site_is_not_accepted():
    from app.jobs.website import list_snapshots
    before = len(list_snapshots("wienergy"))
    moved = T.TMP / "news-weg"
    (WEB / "news").rename(moved)
    (WEB / "img").rename(T.TMP / "img-weg")
    run = _backup()
    r = state.get_run(run.id)
    assert r["status"] == "failed" and any("statt bisher" in l["msg"] for l in r["logs"])
    assert len(list_snapshots("wienergy")) == before
    moved.rename(WEB / "news")
    (T.TMP / "img-weg").rename(WEB / "img")


def test_restore_preview_changes_nothing():
    from app.jobs.website import list_snapshots, run_website_restore
    oldest = list_snapshots("wienergy")[-1]["name"]
    run = run_website_restore(C.load_config(), "wienergy", oldest, "prognose", "wienergy", "copy", True)
    r = state.get_run(run.id)
    assert r["status"] == "ok" and any("würde kopieren: data.json" in l["msg"] for l in r["logs"])
    assert (WEB / "prognose/data.json").read_text() == '{"kw": 2}'


def test_restore_single_file_and_directory():
    from app.jobs.website import list_snapshots, run_website_restore
    oldest = list_snapshots("wienergy")[-1]["name"]
    _write("index.html", "GEHACKT")
    run = run_website_restore(C.load_config(), "wienergy", oldest, "index.html", "wienergy", "copy", False)
    assert run.status == "ok", state.get_run(run.id)["logs"]
    assert (WEB / "index.html").read_text() == "<h1>WiEnergy</h1>"
    run = run_website_restore(C.load_config(), "wienergy", oldest, "news", "wienergy", "copy", False)
    assert run.status == "ok" and (WEB / "news/artikel0.html").exists()


def test_restore_full_sync_keeps_excluded():
    from app.jobs.website import list_snapshots, run_website_restore
    newest = list_snapshots("wienergy")[0]["name"]
    _write("schadcode.php", "<?php evil(); ?>")
    run = run_website_restore(C.load_config(), "wienergy", newest, "", "wienergy", "sync", False)
    r = state.get_run(run.id)
    assert r["status"] == "ok", r["logs"]
    assert not (WEB / "schadcode.php").exists()
    assert (WEB / "cache/tmp.bin").exists()  # ausgeschlossen -> nicht gelöscht
    assert not (WEB / "news/artikel0.html").exists()  # Stand ohne artikel0
    assert (WEB / "prognose/data.json").read_text() == '{"kw": 2}'


def test_path_traversal_and_wrong_password():
    from app.jobs.website import WebsiteError, run_website_restore, safe_rel, list_snapshots
    with pytest.raises(WebsiteError):
        safe_rel("../../etc/passwd")
    assert safe_rel("/a//b/./c") == "a/b/c"
    snap = list_snapshots("wienergy")[0]["name"]
    run = run_website_restore(C.load_config(), "wienergy", snap, "../state.db", "wienergy", "copy", True)
    assert run.status == "failed"
    from app.jobs.website import run_website_backup
    bad = C.parse_config(C.CONFIG_PATH.read_text().replace("password: pw\n    path: /htdocs",
                                                          "password: falsch\n    path: /htdocs"))
    run = run_website_backup(bad)
    r = state.get_run(run.id)
    assert r["status"] == "failed" and any("Login" in l["msg"] for l in r["logs"])


def test_website_ui():
    from fastapi.testclient import TestClient
    import app.web as Wb
    from app.jobs.website import list_snapshots
    Wb.UI_PASSWORD = "x"
    a = ("admin", "x")
    snap = list_snapshots("wienergy")[0]["name"]
    with TestClient(Wb.app) as c:
        assert "eeg-wienergy.at" in c.get("/websites", auth=a).text
        r = c.get(f"/websites/wienergy/{snap}?path=prognose", auth=a)
        assert r.status_code == 200 and "data.json" in r.text
        assert c.get(f"/websites/wienergy/{snap}/download?path=prognose/data.json", auth=a).text == '{"kw": 2}'
        z = c.get(f"/websites/wienergy/{snap}/download?path=news", auth=a)
        assert z.status_code == 200 and z.content[:2] == b"PK"
        assert c.get(f"/websites/wienergy/{snap}?path=../..", auth=a).status_code == 404
        r = c.post("/test", auth=a)
        assert "verbunden" in r.text and "index.html" in r.text
        assert "Websites" in c.get("/", auth=a).text
