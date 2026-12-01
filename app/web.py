"""Weboberfläche der Appliance."""
from __future__ import annotations

import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from . import retention, state
from .api_client import EegApi
from .config import (ALL_SECTIONS, CONFIG_PATH, default_config, load_config, read_config_text,
                     save_config_dict, save_config_text)
from .hostops import HostOps, same_filesystem_warning
from .jobs.backup import BACKUP_DIR, list_local
from .jobs import website as W
from .remote import api_endpoint, ensure_key, public_key
from .runner import Scheduler, current_job, start
from .targets import Target

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

HERE = Path(__file__).parent
UI_USER = os.environ.get("UI_USER", "admin")
UI_PASSWORD = os.environ.get("UI_PASSWORD", "")

tpl = Jinja2Templates(directory=HERE / "templates")
security = HTTPBasic()
scheduler: Optional[Scheduler] = None


def auth(creds: HTTPBasicCredentials = Depends(security)) -> str:
    if not UI_PASSWORD:
        raise HTTPException(503, "UI_PASSWORD ist nicht gesetzt")
    ok = secrets.compare_digest(creds.username.encode(), UI_USER.encode()) and \
        secrets.compare_digest(creds.password.encode(), UI_PASSWORD.encode())
    if not ok:
        raise HTTPException(401, "Anmeldung erforderlich", headers={"WWW-Authenticate": "Basic"})
    return creds.username


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(load_config().timezone)
    except Exception:
        return ZoneInfo("Europe/Vienna")


def localtime(value) -> str:
    if not value:
        return "–"
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if value.tzinfo is None:
        return value.strftime("%d.%m.%Y %H:%M")
    return value.astimezone(_tz()).strftime("%d.%m.%Y %H:%M")


def size(n) -> str:
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def backup_time(name: str) -> str:
    try:
        return localtime(datetime.strptime(name, "%Y-%m-%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC")))
    except ValueError:
        return name


tpl.env.filters.update(localtime=localtime, size=size, backup_time=backup_time)


def _startup():
    global scheduler
    state.mark_interrupted_runs()
    try:
        ensure_key()
    except Exception as e:
        logging.getLogger("eegbackup").warning("SSH-Schlüssel nicht erzeugt: %s", e)
    scheduler = Scheduler()
    scheduler.reload()


@asynccontextmanager
async def lifespan(_app):
    _startup()
    yield
    if scheduler:
        scheduler.s.shutdown(wait=False)


app = FastAPI(title="eegabrechnung-backup", docs_url=None, redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


REPO_URL = "https://github.com/WiEnergy/eegabrechnung-backup"
# Fußzeile: fest, nicht über die Konfiguration änderbar
FOOTER = {"owner": "EEG WiEnergy", "email": "office@eeg-wienergy.at", "website": "https://eeg-wienergy.at"}


def _branding():
    from .config import BrandingConfig
    try:
        return load_config().branding
    except Exception:
        return BrandingConfig()


def _render(request: Request, name: str, **ctx):
    ctx.setdefault("running", current_job())
    ctx.setdefault("brand", _branding())
    ctx.setdefault("year", datetime.now().year)
    ctx.setdefault("repo_url", REPO_URL)
    ctx.setdefault("footer", FOOTER)
    ctx.setdefault("logo_ver", _logo_version())
    return tpl.TemplateResponse(request, name, ctx)


def _logo_version() -> int:
    from .config import DATA_DIR
    f = DATA_DIR / "mark.png"
    return int(f.stat().st_mtime) if f.is_file() else 0


@app.post("/config/logo")
async def config_logo(request: Request, _: str = Depends(auth)):
    """Logo oben links hochladen (PNG/JPG/SVG-frei) oder mit reset=1 zurücksetzen."""
    from .config import DATA_DIR
    form = await request.form()
    target = DATA_DIR / "mark.png"
    if form.get("reset"):
        target.unlink(missing_ok=True)
        return JSONResponse({"ok": True})
    up = form.get("logo")
    if up is None or not hasattr(up, "read"):
        return JSONResponse({"ok": False, "error": "keine Datei"}, 400)
    data = await up.read()
    if len(data) > 5 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "Datei größer als 5 MB"}, 400)
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im = im.convert("RGBA")
        bbox = im.getbbox()
        if bbox:
            im = im.crop(bbox)
        im.thumbnail((400, 120))
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        im.save(target, "PNG", optimize=True)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"kein gültiges Bild ({e})"}, 400)
    return JSONResponse({"ok": True})


@app.get("/brand/{name}.png")
def brand_image(name: str):
    """Logo (logo.png), Symbol (icon.png) und Kopfzeilen-Bild (mark.png); eigene Dateien im Datenverzeichnis haben Vorrang."""
    from .config import DATA_DIR
    if name not in ("logo", "icon", "mark"):
        raise HTTPException(404)
    own = DATA_DIR / f"{name}.png"
    return FileResponse(own if own.is_file() else HERE / f"static/brand/{name}.png", media_type="image/png")


@app.get("/health")
def health():
    return {"status": "ok", "running": current_job()}


def _inst_text(cfg, key) -> str:
    from .diagram import _host
    i = cfg.instances.get(key)
    if not i:
        return key
    return f"{i.label or key} ({_host(i)})"


def _overview_info(cfg) -> dict:
    from .diagram import describe_cron
    from .jobs.website import list_snapshots
    from .config import DATA_DIR
    import json as _json
    b, r = cfg.backup, cfg.replication
    lb = state.last_run("backup")
    res = (lb or {}).get("summary", {}).get("targets") or {}
    local = list_local()
    ret = b.retention
    backup = {
        "last": lb, "schedule": describe_cron(b.schedule),
        "contents": [n for n, on in (("Gemeinschafts-Exporte", b.eeg_export.enabled), ("Datenbank", b.database.enabled),
                                     ("Dateien", b.files.enabled), ("Einstellungen", b.app_config.enabled)) if on],
        "local_count": len(local), "local_bytes": sum(x["bytes"] for x in local),
        "retention": f"{ret.daily} Tage, {ret.weekly} Wochen, {ret.monthly} Monate" + (f", {ret.yearly} Jahre" if ret.yearly else ""),
        "targets": [{"name": t.name, "state": ("off" if not t.enabled else
                                              {"ok": "ok", "failed": "failed"}.get(res.get(t.name), "none"))}
                    for t in b.targets],
    }
    repl = {"last": state.last_run("replication"), "schedule": describe_cron(r.schedule),
            "jobs": [f"{cfg.label(j.source)} → {cfg.label(j.target)}" for j in r.jobs],
            "mapped": len([m for m in state.list_mappings()
                           if any(m["source_instance"] == j.source and m["target_instance"] == j.target for j in r.jobs)])}
    backup["sources"] = [_inst_text(cfg, k) for k in cfg.backup_sources]
    backup["extra"] = sum(len(cfg.instances[k].compose.extra_containers) for k in cfg.backup_sources)
    lw = state.last_run("website")
    wres = (lw or {}).get("summary", {}).get("sites") or {}
    sites, nsnap = [], 0
    for site in cfg.websites.sites:
        snaps = list_snapshots(site.name)
        nsnap += len(snaps)
        top = snaps[0] if snaps else {}
        sites.append({"label": site.label or site.name, "snap": top.get("name"), "files": top.get("files"),
                      "bytes": top.get("bytes"), "result": wres.get(site.name)})
    web = {"last": lw, "schedule": describe_cron(cfg.websites.schedule), "sites": sites, "snaps": nsnap}
    runs = state.list_runs(30, "checks")
    lc = next((x for x in runs if not x["summary"].get("partial") and x["status"] != "running"), None)
    top = [f for f in (lc or {}).get("summary", {}).get("findings", []) if f["status"] in ("fail", "warn")]
    top.sort(key=lambda f: 0 if f["status"] == "fail" else 1)
    c = cfg.checks
    mrows = (lc or {}).get("summary", {}).get("members") if lc else None
    checks = {"last": lc, "schedule": describe_cron(c.schedule), "top": top[:4],
              "members": None if mrows is None else {"warn": sum(1 for r in mrows if r["severity"] == "warn"),
                                                     "info": sum(1 for r in mrows if r["severity"] != "warn")},
              "auto": [n for n, on in (("EDA-Abruf", c.auto_poll_eda), ("fehlende Daten anfordern", c.auto_request_missing),
                                       ("Abrechnungsentwurf", c.auto_billing_draft)) if on]}
    test = None
    try:
        test = _json.loads((DATA_DIR / "last_test.json").read_text())
    except Exception:
        pass
    n = cfg.notifications
    keys = list(dict.fromkeys(cfg.backup_sources + ([j.target for j in r.jobs] if r.enabled else [])))
    conn = {"test": test, "failed": sum(1 for x in (test or {}).get("results", []) if x[1] is False),
            "instances": [_inst_text(cfg, k) for k in keys],
            "missing": sum(1 for x in cfg.secrets() if x["required"] and not x["set"]),
            "notify": [x for x, on in (("E-Mail", n.email), ("Healthcheck", n.healthcheck_url), ("Webhook", n.webhook_url)) if on]}
    return {"backup": backup, "repl": repl, "web": web, "checks": checks, "conn": conn}


@app.get("/", response_class=HTMLResponse)
def index(request: Request, _: str = Depends(auth), msg: str = ""):
    cfg_error = None
    cfg = None
    try:
        cfg = load_config()
    except FileNotFoundError:
        cfg_error = "Noch keine Konfiguration – bitte unter „Konfiguration“ anlegen."
    except Exception as e:
        cfg_error = f"Konfiguration ungültig: {e}"
    diagram = info = None
    if cfg:
        from .diagram import build_svg, status_from_runs
        try:
            last = {k: state.last_run(k) for k in ("backup", "replication", "website", "checks")}
            from . import inventory
            diagram = build_svg(cfg, status_from_runs(cfg, last), inventory.load())
        except Exception:
            logging.getLogger("eegbackup").exception("Übersicht nicht erzeugt")
        info = _overview_info(cfg)
    return _render(
        request, "index.html", cfg=cfg, cfg_error=cfg_error, msg=msg, diagram=diagram, info=info,
        sched_error=scheduler.error if scheduler else None,
        next_runs=scheduler.next_runs() if scheduler else {},
        runs=state.list_runs(15),
    )


@app.get("/replication", response_class=HTMLResponse)
def replication_page(request: Request, _: str = Depends(auth), msg: str = ""):
    from .diagram import describe_cron
    try:
        cfg = load_config()
    except Exception:
        cfg = None
    info = {}
    if cfg:
        r = cfg.replication
        info = {"jobs": [(_inst_text(cfg, j.source), _inst_text(cfg, j.target)) for j in r.jobs],
                "schedule": describe_cron(r.schedule)}
    return _render(request, "replication.html", cfg=cfg, info=info, msg=msg, mappings=state.list_mappings(),
                   history=state.list_runs(15, "replication"),
                   next_run=(scheduler.next_runs().get("replication") if scheduler else None))


@app.get("/connections", response_class=HTMLResponse)
def connections_page(request: Request, _: str = Depends(auth), msg: str = ""):
    import json as _json
    from .config import DATA_DIR
    try:
        cfg = load_config()
    except Exception:
        cfg = None
    test = None
    try:
        test = _json.loads((DATA_DIR / "last_test.json").read_text())
    except Exception:
        pass
    return _render(request, "connections.html", cfg=cfg, test=test, msg=msg, pubkey=public_key())


@app.post("/run/{kind}")
def run_now(kind: str, _: str = Depends(auth)):
    if kind not in ("backup", "replication", "website"):
        raise HTTPException(404)
    try:
        ok = start(kind)
    except Exception as e:
        return RedirectResponse(f"/?msg=Fehler: {e}", 303)
    back = {"replication": "/replication"}.get(kind, "/")
    return RedirectResponse(back + "?msg=" + ("Gestartet" if ok else "Es läuft bereits ein Job"), 303)


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(request: Request, run_id: int, _: str = Depends(auth)):
    run = state.get_run(run_id)
    if not run:
        raise HTTPException(404)
    return _render(request, "run.html", run=run)


@app.get("/backups", response_class=HTMLResponse)
def backups(request: Request, msg: str = "", _: str = Depends(auth)):
    from .jobs.hostrestore import LABELS, RESTORABLE, list_safety
    try:
        cfg = load_config()
        instances = list(cfg.instances)
        host_instances = [k for k, i in cfg.instances.items() if i.host_access != "none"]
        labels = {k: (i.label or k) for k, i in cfg.instances.items()}
    except Exception:
        instances, host_instances, labels = [], [], {}
    bl = list_local()
    for b in bl:
        b["groups"] = _backup_groups(b, labels)
    kind_labels = {"eeg_export": "Gemeinschaft", **LABELS}
    notes = {"database": "Die eegabrechnung wird kurz angehalten, die Datenbank aus der Sicherung eingespielt "
                         "und die Anwendung wieder gestartet.",
             "volume": "Ersetzt den Inhalt dieses Volumes/Verzeichnisses; die eegabrechnung wird dafür kurz angehalten.",
             "app_config": "Schreibt .env, Compose-Dateien und Caddyfile zurück; wirksam nach 'docker compose up -d'.",
             "extra_database": "Spielt den Datenbank-Dump in den laufenden Container ein.",
             "extra_volume": "Ersetzt den Inhalt dieses Volumes; der Container wird dafür kurz angehalten.",
             "extra_config": "Schreibt die Compose-Konfiguration des Projekts zurück."}
    return _render(request, "backups.html", backups=bl, instances=instances, host_instances=host_instances,
                   labels=labels, safety=list_safety(), kind_labels=kind_labels, restorable=RESTORABLE,
                   item_notes=notes, msg=msg)


def _backup_groups(b: dict, labels: dict) -> list[dict]:
    """Gliedert eine Sicherung je Quelle: Gemeinschaften, eegabrechnung selbst, weitere Container."""
    from .jobs.hostrestore import EEG_KINDS, EXTRA_KINDS
    groups: dict = {}
    for i in b["items"]:
        src = i.get("source") or next(iter(b.get("sources") or {}), "")
        name = labels.get(src, src) or "Quelle"
        k = i["kind"]
        if k == "eeg_export":
            key, title = (src, "eeg"), f"Gemeinschaften · {name}"
        elif k.startswith("extra_"):
            key, title = (src, "c", i.get("container")), f"Container {i.get('container')} · {name}"
        else:
            key, title = (src, "app"), f"eegabrechnung · {name}"
        g = groups.setdefault(key, {"title": title, "source": src, "items": [], "files": []})
        g["items"].append(i)
        if k in EEG_KINDS or k in EXTRA_KINDS:
            g["files"].append(i["file"])
    for key, g in groups.items():
        if key[1] == "app":
            g["button"] = "Alles wiederherstellen (Datenbank, Daten, Konfiguration)…"
            g["note"] = ("Stellt die komplette eegabrechnung-Installation auf diesen Stand zurück. "
                         "Die Anwendung wird währenddessen angehalten.")
        elif key[1] == "c":
            g["button"] = "Container wiederherstellen…"
            g["note"] = ("Stellt Konfiguration, Datenbank und Daten dieses Containers wieder her. "
                         "Der Container wird währenddessen angehalten.")
        else:
            g["files"] = []
        if key[1] == "app" and len(g["files"]) < 2:
            g["files"] = []  # einzelnes Element: Link in der Zeile genügt
    order = {"app": 0, "eeg": 1, "c": 2}
    return [groups[k] for k in sorted(groups, key=lambda k: (k[0], order[k[1]], k[2] if len(k) > 2 else ""))]


@app.get("/backups/{name}/{path:path}")
def download(name: str, path: str, _: str = Depends(auth)):
    base = (BACKUP_DIR / name).resolve()
    f = (base / path).resolve()
    if not str(f).startswith(str(BACKUP_DIR.resolve()) + os.sep) or not f.is_relative_to(base) or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, filename=f.name)


@app.post("/restore")
def restore(backup_name: str = Form(...), eeg_id: str = Form(...), instance: str = Form(...),
            target_eeg_id: str = Form(""), confirm: str = Form(""), _: str = Depends(auth)):
    if confirm.strip() != "WIEDERHERSTELLEN":
        return RedirectResponse("/?msg=Restore abgebrochen: Bestätigung fehlt", 303)
    create = target_eeg_id.strip().lower() in ("", "neu", "new")
    ok = start("restore", backup_name=backup_name, eeg_id=eeg_id, instance=instance,
               target_eeg_id=None if create else target_eeg_id.strip(), create=create)
    return RedirectResponse("/?msg=" + ("Restore gestartet" if ok else "Es läuft bereits ein Job"), 303)


@app.post("/restore/host")
def restore_host(backup_name: str = Form(...), files: list[str] = Form(...), instance: str = Form(...),
                 confirm: str = Form(""), _: str = Depends(auth)):
    if confirm.strip() != "WIEDERHERSTELLEN":
        return RedirectResponse("/backups?msg=Wiederherstellung abgebrochen: Bestätigung fehlt", 303)
    if not retention.parse(backup_name):
        raise HTTPException(400)
    ok = start("host-restore", backup_name=backup_name, files=files, instance=instance)
    if not ok:
        return RedirectResponse("/backups?msg=Es läuft bereits ein Job", 303)
    import time
    time.sleep(0.3)
    last = state.last_run("host-restore")
    return RedirectResponse(f"/runs/{last['id']}" if last else "/backups", 303)


@app.get("/safety/{name}/{path:path}")
def safety_download(name: str, path: str, _: str = Depends(auth)):
    from .jobs.hostrestore import SAFETY_DIR
    root = SAFETY_DIR.resolve()
    base = (SAFETY_DIR / name).resolve()
    f = (base / path).resolve()
    if not base.is_relative_to(root) or base == root or not f.is_relative_to(base) or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, filename=f.name)


@app.post("/mappings/delete")
def mapping_delete(source_instance: str = Form(...), target_instance: str = Form(...),
                   source_id: str = Form(...), _: str = Depends(auth)):
    state.delete_mapping(source_instance, target_instance, source_id)
    return RedirectResponse("/replication?msg=Zuordnung entfernt", 303)


def _env_set() -> list[str]:
    """Namen (nie Werte) der gesetzten Passwort-Variablen."""
    return sorted(k for k, v in os.environ.items()
                  if v and re.search(r"(_PASSWORD|_SECRET_KEY|_SALT)$", k) and k != "UI_PASSWORD")


@app.get("/config", response_class=HTMLResponse)
def config_get(request: Request, _: str = Depends(auth)):
    note = None
    try:
        cfg = load_config()
    except FileNotFoundError:
        cfg = default_config()
        note = "Noch keine Konfiguration gespeichert – Vorschlag mit Standardwerten. Bitte anpassen und speichern."
    except Exception as e:
        cfg = default_config()
        note = f"Die gespeicherte Konfiguration ist ungültig ({e}). Angezeigt werden Standardwerte."
    data = cfg.model_dump(mode="json", exclude_none=True)
    return _render(request, "config_form.html", data=data, env_set=_env_set(), pubkey=public_key(),
                   note=note, sections=ALL_SECTIONS)


@app.post("/config")
async def config_post(request: Request, _: str = Depends(auth)):
    try:
        raw = await request.json()
        cfg = save_config_dict(raw)
    except ValidationError as e:
        msgs = []
        de = {"Field required": "Angabe fehlt", "Input should be a valid integer": "muss eine Zahl sein",
              "Input should be a valid string": "muss ein Text sein"}
        names = {"instances": "eegabrechnung", "primary": "Produktion", "standby": "Standby", "backup": "Backup",
                 "targets": "Speicherort", "websites": "Websites", "sites": "Website", "notifications":
                 "Benachrichtigung", "email": "E-Mail", "sender": "Absender", "to": "Empfänger", "host": "Server",
                 "user": "Benutzer", "replication": "Standby-Abrechnung", "schedule": "Zeitplan", "name": "Name"}
        for err in e.errors():
            loc = " › ".join(names.get(str(x), str(x + 1) if isinstance(x, int) else str(x)) for x in err["loc"])
            msg = de.get(err["msg"], err["msg"].removeprefix("Value error, "))
            msgs.append(f"{loc}: {msg}" if loc else msg)
        return JSONResponse({"ok": False, "errors": msgs}, 400)
    except Exception as e:
        return JSONResponse({"ok": False, "errors": [str(e)]}, 400)
    if scheduler:
        scheduler.reload()
    return {"ok": True, "secrets": cfg.secrets(),
            "warning": scheduler.error if scheduler and scheduler.error else None}


@app.get("/config/yaml", response_class=HTMLResponse)
def config_yaml_get(request: Request, _: str = Depends(auth)):
    return _render(request, "config.html", text=read_config_text(), error=None, saved=False,
                   pubkey=public_key(), path=str(CONFIG_PATH), sections=ALL_SECTIONS)


@app.post("/config/yaml", response_class=HTMLResponse)
def config_yaml_post(request: Request, text: str = Form(...), _: str = Depends(auth)):
    error, saved = None, False
    try:
        save_config_text(text.replace("\r\n", "\n"))
        saved = True
        if scheduler:
            scheduler.reload()
            if scheduler.error:
                error = scheduler.error
    except Exception as e:
        error = str(e)
    return _render(request, "config.html", text=read_config_text() if saved else text, error=error,
                   saved=saved, pubkey=public_key(), path=str(CONFIG_PATH), sections=ALL_SECTIONS)


@app.post("/test")
def test(request: Request, _: str = Depends(auth)):
    """Verbindungstest aller Instanzen und Ziele; Ergebnis wird gespeichert und angezeigt."""
    import json as _json
    from .config import DATA_DIR
    results = []
    try:
        cfg = load_config()
    except Exception as e:
        cfg = None
        results = [("Konfiguration", False, str(e))]
    if cfg is not None:
        results = _run_tests(cfg)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "last_test.json").write_text(_json.dumps({"at": state.now(), "results": results}, ensure_ascii=False))
    return RedirectResponse("/connections", 303)


def _run_tests(cfg) -> list:
    results = []
    for key, inst in cfg.instances.items():
        label = f"Instanz {key}" + (f" ({inst.label})" if inst.label else "")
        try:
            with api_endpoint(inst) as url, EegApi(url, inst.api) as api:
                eegs = api.list_eegs()
            results.append((f"{label}: API", True,
                            f"Login ok, {len(eegs)} EEG(s): " + ", ".join(e.get("name", "?") for e in eegs[:20])))
        except Exception as e:
            results.append((f"{label}: API", False, str(e)))
        if inst.host_access != "none":
            try:
                p = HostOps(inst).probe()
                results.append((f"{label}: Host ({inst.host_access})", True,
                                f"Postgres: {p['postgres_container']}, Volumes: {', '.join(p['volumes']) or '–'}, "
                                f"Version: {p['app_version']}"))
            except Exception as e:
                results.append((f"{label}: Host ({inst.host_access})", False, str(e)))
            fs_warn = same_filesystem_warning(inst)
            if fs_warn:
                results.append((f"{label}: Dateisystem", False, fs_warn))
    for t in cfg.backup.targets:
        try:
            results.append((f"Ziel {t.name} ({t.type})", True, Target(t).test()))
        except Exception as e:
            results.append((f"Ziel {t.name} ({t.type})", False, str(e)))
    for site in cfg.websites.sites:
        try:
            results.append((f"Website {site.name} ({site.protocol}://{site.host}{site.path})", True,
                            W.probe_site(site)))
        except Exception as e:
            results.append((f"Website {site.name} ({site.protocol}://{site.host})", False, str(e)))
    if cfg.notifications.email:
        results.append(("E-Mail", None, "wird nicht automatisch getestet – Button „Test-Mail“ nutzen"))
    return results


@app.post("/test-mail")
def test_mail(_: str = Depends(auth)):
    from .notify import send_mail
    try:
        cfg = load_config()
        send_mail(cfg, f"[{cfg.branding.name}] Test", "Test-Nachricht der Backup-Appliance.")
        return RedirectResponse("/connections?msg=Test-Mail versendet", 303)
    except Exception as e:
        from urllib.parse import quote
        return RedirectResponse("/connections?msg=" + quote(f"Test-Mail fehlgeschlagen: {e}"), 303)


@app.get("/api/status")
def api_status(_: str = Depends(auth)):
    return JSONResponse({
        "running": current_job(),
        "last_backup": state.last_run("backup"),
        "last_replication": state.last_run("replication"),
        "next_runs": {k: v.isoformat() if v else None for k, v in (scheduler.next_runs() if scheduler else {}).items()},
    })


# ------------------------------------------------------------------ Websites

def _sites():
    try:
        return load_config().websites
    except Exception:
        return None


@app.get("/websites", response_class=HTMLResponse)
def websites(request: Request, _: str = Depends(auth), msg: str = ""):
    wc = _sites()
    sites = []
    for s in (wc.sites if wc else []):
        sites.append({"cfg": s, "snaps": W.list_snapshots(s.name)})
    return _render(request, "websites.html", wc=wc, sites=sites, msg=msg,
                   last=state.list_runs(10, "website") + state.list_runs(10, "website-restore"))


@app.post("/websites/run")
def websites_run(site: str = Form(""), _: str = Depends(auth)):
    ok = start("website", only=site or None)
    return RedirectResponse("/websites?msg=" + ("Sicherung gestartet" if ok else "Es läuft bereits ein Job"), 303)


@app.get("/websites/{site}/{snap}", response_class=HTMLResponse)
def website_browse(request: Request, site: str, snap: str, path: str = "", msg: str = "",
                   _: str = Depends(auth)):
    try:
        root = W.snapshot_dir(site, snap)
        rel = W.safe_rel(path)
    except W.WebsiteError as e:
        raise HTTPException(404, str(e))
    d = root / rel if rel else root
    if not d.is_dir():
        raise HTTPException(404)
    entries = []
    for e in sorted(d.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        st = e.stat()
        entries.append({"name": e.name, "dir": e.is_dir(), "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime).astimezone(),
                        "rel": f"{rel}/{e.name}" if rel else e.name})
    crumbs, acc = [], ""
    for part in rel.split("/") if rel else []:
        acc = f"{acc}/{part}" if acc else part
        crumbs.append((part, acc))
    wc = _sites()
    meta = next((x for x in W.list_snapshots(site) if x["name"] == snap), {})
    return _render(request, "website_browse.html", site=site, snap=snap, rel=rel, entries=entries,
                   crumbs=crumbs, meta=meta, msg=msg, sites=[x.name for x in (wc.sites if wc else [])])


@app.get("/websites/{site}/{snap}/download")
def website_download(site: str, snap: str, path: str = "", _: str = Depends(auth)):
    try:
        root = W.snapshot_dir(site, snap)
        rel = W.safe_rel(path)
        f = root / rel if rel else root
        if f.is_file():
            return FileResponse(f, filename=f.name)
        z = W.zip_path(site, snap, rel)
    except W.WebsiteError as e:
        raise HTTPException(404, str(e))
    from starlette.background import BackgroundTask
    return FileResponse(z, filename=z.name, background=BackgroundTask(z.unlink))


@app.post("/websites/restore")
def website_restore(site: str = Form(...), snap: str = Form(...), path: str = Form(""),
                    target_site: str = Form(...), mode: str = Form("copy"), dry_run: str = Form(""),
                    confirm: str = Form(""), _: str = Depends(auth)):
    dry = dry_run == "on"
    if not dry and confirm.strip() != "WIEDERHERSTELLEN":
        from urllib.parse import quote
        return RedirectResponse(f"/websites/{site}/{snap}?path={quote(path)}&msg=" + quote("Abgebrochen: Bestätigung fehlt"), 303)
    ok = start("website-restore", site=site, snap=snap, path=path, target_site=target_site,
               mode=mode, dry_run=dry)
    if not ok:
        return RedirectResponse("/websites?msg=Es läuft bereits ein Job", 303)
    import time as _t
    _t.sleep(0.3)
    last = state.last_run("website-restore")
    return RedirectResponse(f"/runs/{last['id']}" if last else "/websites", 303)


# ------------------------------------------------------------------ Prüfungen

@app.get("/checks", response_class=HTMLResponse)
def checks_page(request: Request, _: str = Depends(auth), msg: str = ""):
    try:
        cfg = load_config()
    except Exception:
        cfg = None
    runs = state.list_runs(30, "checks")
    # Ergebnisliste aus der letzten vollständigen Prüfung (Aktionen für eine einzelne EEG sind Teilläufe)
    last = next((r for r in runs if not r["summary"].get("partial") and r["status"] != "running"), None)
    last_action = runs[0] if runs and runs[0]["summary"].get("partial") and (not last or runs[0]["id"] > last["id"]) else None
    groups: dict = {}
    for f in (last or {}).get("summary", {}).get("findings", []) if last else []:
        title = " · ".join(x for x in (f.get("instance_label"), f.get("eeg")) if x) or "Appliance"
        groups.setdefault(title, []).append(f)
    order = {"fail": 0, "warn": 1, "info": 2, "ok": 3}
    for k in groups:
        groups[k].sort(key=lambda x: order.get(x["status"], 9))
    return _render(request, "checks.html", cfg=cfg, last=last, last_action=last_action, groups=groups, msg=msg,
                   history=state.list_runs(10, "checks"), requests=state.list_eda_requests(30),
                   next_run=(scheduler.next_runs().get("checks") if scheduler else None))


@app.post("/checks/run")
def checks_run(action: str = Form(""), eeg_id: str = Form(""), instance: str = Form(""), _: str = Depends(auth)):
    if action and action not in ("poll", "request_missing", "billing_draft"):
        raise HTTPException(400)
    ok = start("checks", action=action or None, action_eeg=eeg_id or None, action_instance=instance or None)
    return RedirectResponse("/checks?msg=" + ("Gestartet – Ergebnis erscheint in wenigen Sekunden" if ok
                                              else "Es läuft bereits ein Job"), 303)


# ------------------------------------------------------------------ Mitglieder & Zählpunkte

def _member_rows():
    runs = state.list_runs(30, "checks")
    last = next((r for r in runs if not r["summary"].get("partial") and r["status"] != "running"), None)
    return last, (last or {}).get("summary", {}).get("members", []) if last else []


@app.get("/members", response_class=HTMLResponse)
def members_page(request: Request, _: str = Depends(auth), eeg: str = "", cat: str = "", sev: str = "",
                 instance: str = ""):
    from .jobs.members import CATEGORIES
    last, rows = _member_rows()
    eegs = sorted({(r.get("instance_label") or "", r["eeg"], r["eeg_id"]) for r in rows})
    sel = [r for r in rows if (not eeg or r["eeg_id"] == eeg) and (not cat or r["category"] == cat)
           and (not sev or r["severity"] == sev) and (not instance or r.get("instance") == instance)]
    counts: dict = {}
    for r in rows if not eeg else [r for r in rows if r["eeg_id"] == eeg]:
        counts[r["category"]] = counts.get(r["category"], 0) + 1
    return _render(request, "members.html", last=last, rows=sel, total=len(rows), eegs=eegs, counts=counts,
                   categories=CATEGORIES, f_eeg=eeg, f_cat=cat, f_sev=sev)


@app.get("/members.csv")
def members_csv(_: str = Depends(auth), eeg: str = "", cat: str = ""):
    import csv
    import io
    from fastapi.responses import Response
    _, rows = _member_rows()
    rows = [r for r in rows if (not eeg or r["eeg_id"] == eeg) and (not cat or r["category"] == cat)]
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Instanz", "Gemeinschaft", "Mitgliedsnr", "Mitglied", "Status", "Zählpunkt", "Kategorie", "Grund", "Seit", "Link"])
    for r in rows:
        w.writerow([r.get("instance_label"), r["eeg"], r["member_nr"], r["member"], r["member_status"], r["zaehlpunkt"],
                    r["category_label"], r["reason"], r["since"], r["link"]])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=mitglieder-zaehlpunkte.csv"})


# ------------------------------------------------------------------ Container-Suche (Konfiguration)

@app.post("/config/discover")
async def config_discover(request: Request, _: str = Depends(auth)):
    """Sucht auf dem Rechner einer (auch noch nicht gespeicherten) Instanz eegabrechnung
    und listet die übrigen Container zur Auswahl."""
    from .config import InstanceConfig
    try:
        body = await request.json()
        inst = InstanceConfig.model_validate(body.get("instance") or {})
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Angaben unvollständig: {e}"}, 400)
    if inst.host_access == "none":
        return JSONResponse({"ok": False, "error": "Host-Zugriff ist ausgeschaltet"}, 400)
    try:
        ops = HostOps(inst)
        d = ops.discover()
        key = body.get("key")
        if key:
            try:
                from . import inventory
                from .hostops import host_health
                inventory.save(key, host_health(inst))
            except Exception:
                pass
        return {"ok": True, "eegabrechnung": d, "version": ops.app_version(), "containers": ops.list_containers()}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, 400)
