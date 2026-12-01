import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _f in (ROOT / "tests/fakebin").iterdir():
    _f.chmod(0o755)
os.environ.setdefault("RCLONE_BIN", str(ROOT / "tests/fakebin/rclone"))
sys.path.insert(0, str(ROOT))

from app import retention  # noqa: E402
from app.config import InstanceConfig, Retention, TargetConfig  # noqa: E402


def names(days):
    base = datetime(2026, 12, 1, 2, 15)
    return [(base - timedelta(days=d)).strftime(retention.FMT) for d in range(days)]


def test_gfs():
    n = names(400)
    keep = retention.select_keep(n, Retention(keep_last=2, daily=7, weekly=4, monthly=12, yearly=2))
    assert all(x in keep for x in n[:7])  # 7 Tagessicherungen
    assert len(keep) <= 2 + 7 + 4 + 12 + 2
    assert len([k for k in keep if k.startswith("2025")]) >= 1  # Jahres-/Monatssicherung reicht zurück
    assert set(retention.select_delete(n, Retention())) == set(n) - retention.select_keep(n, Retention())
    assert retention.select_delete(["foo", "2026-01-01"], Retention(keep_last=0, daily=0, weekly=0, monthly=0)) == []


def test_rclone_configs():
    from app.targets import build_rclone_config
    t, r = build_rclone_config(TargetConfig(name="nas", type="smb", host="nas", user="u", password="p", share="bk"))
    assert "type = smb" in t and "pass = OBS" in t and r == "t_nas:bk/eegabrechnung-backup"
    t, r = build_rclone_config(TargetConfig(name="s3", type="s3", bucket="b", access_key_id="a",
                                            secret_access_key="s", endpoint="https://x", encrypt=True,
                                            encrypt_password="k"))
    assert "type = crypt" in t and "remote = t_s3:b/eegabrechnung-backup" in t and r == "c_s3:"
    t, r = build_rclone_config(TargetConfig(name="sb", type="sftp", host="h", user="u", port=23))
    assert "key_file" in t and "port = 23" in t


def test_ssh_argv_and_tunnel_target():
    from app.remote import Executor
    i = InstanceConfig.model_validate({"api": {"url": "http://127.0.0.1:8101/api/v1", "email": "a"},
                                       "tunnel": True, "host_access": "ssh",
                                       "ssh": {"host": "eeg.local", "user": "bk"}})
    assert i.api.url == "http://127.0.0.1:8101" and i.api_target() == ("127.0.0.1", 8101)
    argv = Executor(i)._argv("docker ps")
    assert argv[0] == "ssh" and "bk@eeg.local" in argv and argv[-1] == "docker ps"


def test_example_config_is_valid():
    from app.config import parse_config
    cfg = parse_config((ROOT / "config.example.yaml").read_text())
    assert cfg.notifications.send == "failure" and cfg.instances["primary"].compose.dir == ""


def test_website_rclone_config():
    from app.config import WebsiteConfig
    from app.jobs.website import site_rclone_config
    t, r = site_rclone_config(WebsiteConfig(name="w", host="ftp.x", user="u", password="p", path="/htdocs"))
    assert "type = ftp" in t and "explicit_tls = true" in t and "port = 21" in t and r == "w_w:/htdocs"
    t, _ = site_rclone_config(WebsiteConfig(name="w", host="ftp.x", user="u", password="p", protocol="ftps-implicit"))
    assert "tls = true" in t and "port = 990" in t
    t, r = site_rclone_config(WebsiteConfig(name="w", host="h", user="u", protocol="sftp", path="var/www"))
    assert "type = sftp" in t and "key_file" in t and r == "w_w:/var/www"


def test_missing_secret_messages(monkeypatch):
    from app.config import AppConfig
    from app.api_client import ApiError, EegApi
    from app.targets import TargetError, build_rclone_config
    monkeypatch.delenv("PRIMARY_API_PASSWORD", raising=False)
    monkeypatch.delenv("TARGET_CLOUD_SECRET_KEY", raising=False)
    cfg = AppConfig.model_validate({"instances": {"primary": {"api": {"email": "a@b"}}},
                                    "backup": {"targets": [{"name": "cloud", "type": "s3", "bucket": "b",
                                                            "access_key_id": "k"}]}})
    import pytest
    with pytest.raises(ApiError, match="PRIMARY_API_PASSWORD"):
        EegApi("http://127.0.0.1:1", cfg.instances["primary"].api).login()
    with pytest.raises(TargetError, match="TARGET_CLOUD_SECRET_KEY"):
        build_rclone_config(cfg.backup.targets[0])
    names = {s["var"]: s["set"] for s in cfg.secrets()}
    assert names == {"PRIMARY_API_PASSWORD": False, "TARGET_CLOUD_SECRET_KEY": False}
    monkeypatch.setenv("TARGET_CLOUD_SECRET_KEY", "S3CR3T-qq")
    cfg = AppConfig.model_validate(cfg.model_dump())
    assert cfg.backup.targets[0].secret_access_key == "S3CR3T-qq" and "S3CR3T" not in str(cfg.model_dump())


def test_diagram_from_config():
    from app.config import AppConfig
    from app.diagram import build_svg, describe_cron, status_from_runs
    assert describe_cron("15 2 * * *") == "täglich 02:15" and describe_cron("0 */6 * * *") == "alle 6 h"
    assert describe_cron("30 3 * * 0") == "So 03:30"
    from app.config import config_from_dict
    cfg = config_from_dict({
        "instances": {"primary": {"label": "Prod", "api": {"email": "a@b"}, "tunnel": True, "host_access": "ssh",
                                  "ssh": {"host": "host.docker.internal"}},
                      "standby": {"label": "Reserve", "api": {"email": "a@b"}, "tunnel": True, "ssh": {"host": "s.lan"}}},
        "backup": {"targets": [{"name": "nas", "type": "smb", "host": "n", "share": "b", "user": "u"},
                               {"name": "cloud", "type": "s3", "bucket": "bk", "access_key_id": "k", "encrypt": True}]},
        "replication": {"enabled": True},
        "websites": {"enabled": True, "sites": [{"name": "web", "label": "eeg-wienergy.at", "host": "ftp.x", "user": "u"}]},
        "notifications": {"healthcheck_url": "https://hc-ping.com/x"}})
    runs = {"backup": {"status": "failed", "summary": {"targets": {"nas": "ok", "cloud": "failed"}}},
            "replication": {"status": "ok", "summary": {"ok": 2, "failed": 0}}, "website": None, "checks": None}
    st = status_from_runs(cfg, runs)
    assert st["target:nas"] == "ok" and st["target:cloud"] == "failed" and st["app"] == "failed"
    svg = build_svg(cfg, st)
    for s in ("eegabrechnung · Prod", "dieser Rechner", "s.lan", "Speicherort · nas",
              "Speicherort · cloud", "verschlüsselt", "Website · eeg-wienergy.at", "FTPS://ftp.x/", "Healthcheck hc-ping.com",
              "Restore je EEG · alle 6 h", "Standby · Reserve"):
        assert s in svg, s
    assert svg.startswith("<svg") and svg.count("<path") >= 5


def test_old_default_dir_is_cleared():
    from app.config import config_from_dict
    cfg = config_from_dict({"instances": {"primary": {"api": {"email": "a"}, "compose": {"dir": "/srv/eegabrechnung"}}}})
    assert cfg.instances["primary"].compose.dir == ""
