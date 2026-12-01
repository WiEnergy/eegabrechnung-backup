"""Minimaler Nachbau der eegabrechnung-API (Login, EEGs, Backup-Export, Restore) für Tests.
Verhalten wie im Original (api/internal/handler/backup.go): Restore behält die Ziel-EEG-ID,
prüft Version "1", lehnt Dateien > 256 MB ab und ersetzt die enthaltenen Bereiche."""
from __future__ import annotations

import copy
import json
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

SECTIONS = ["members", "meter_points", "tariff_schedules", "billing_runs", "invoices", "participations", "readings"]


def make_app(email="backup@test", password="pw", restore_limit=256 << 20):
    app = FastAPI()
    app.state.eegs = {}   # id -> {"eeg": {...}, sections...}
    app.state.calls = []
    token = "tok-" + uuid.uuid4().hex

    def check(auth):
        if auth != f"Bearer {token}":
            raise HTTPException(401, "unauthorized")

    @app.post("/api/v1/auth/login")
    def login(body: dict):
        if body.get("email") != email or body.get("password") != password:
            return JSONResponse({"error": "invalid credentials"}, 401)
        return {"token": token}

    @app.get("/api/v1/eegs")
    def list_eegs(authorization: str = Header("")):
        check(authorization)
        return [d["eeg"] for d in app.state.eegs.values()]

    @app.get("/api/v1/eegs/{eid}")
    def get_eeg(eid: str, authorization: str = Header("")):
        check(authorization)
        if eid not in app.state.eegs:
            return JSONResponse({"error": "EEG not found"}, 404)
        return app.state.eegs[eid]["eeg"]

    @app.post("/api/v1/eegs", status_code=201)
    def create(body: dict, authorization: str = Header("")):
        check(authorization)
        if not body.get("name"):
            return JSONResponse({"error": "name is required"}, 400)
        eid = str(uuid.uuid4())
        eeg = {"id": eid, "name": body["name"], "gemeinschaft_id": body.get("gemeinschaft_id", ""),
               "gemeinschaft_typ": body.get("gemeinschaft_typ", "EEG"),
               "netzbetreiber": body.get("netzbetreiber", ""), "energy_price": 0}
        app.state.eegs[eid] = {"eeg": eeg, **{s: [] for s in SECTIONS}}
        app.state.calls.append(("create", body))
        return eeg

    @app.get("/api/v1/eegs/{eid}/backup")
    def backup(eid: str, sections: str = "", authorization: str = Header("")):
        check(authorization)
        if eid not in app.state.eegs:
            return JSONResponse({"error": "EEG not found"}, 404)
        d = app.state.eegs[eid]
        inc = sections.split(",") if sections else SECTIONS
        for s in inc:
            if s not in SECTIONS:
                return JSONResponse({"error": "invalid section: " + s}, 400)

        def gen():
            head = {"version": "1", "created_at": datetime.now(timezone.utc).isoformat(),
                    "included": inc, "eeg": d["eeg"]}
            body = json.dumps(head)[:-1]
            yield body.encode()
            for s in SECTIONS[:-1]:
                yield f',"{s}":'.encode() + json.dumps(d[s] if s in inc else []).encode()
            yield b',"readings":['
            if "readings" in inc:
                for i, r in enumerate(d["readings"]):
                    yield (b"," if i else b"") + json.dumps(r).encode()
            yield b"]}\n"
        return StreamingResponse(gen(), media_type="application/json")

    @app.post("/api/v1/eegs/{eid}/restore")
    async def restore(eid: str, file: UploadFile = File(...), authorization: str = Header("")):
        check(authorization)
        if eid not in app.state.eegs:
            return JSONResponse({"error": "EEG not found"}, 404)
        data = await file.read()
        if len(data) > restore_limit:
            return JSONResponse({"error": "failed to parse multipart form"}, 400)
        b = json.loads(data)
        if b.get("version") != "1":
            return JSONResponse({"error": "unsupported backup version"}, 400)
        src_id = b["eeg"]["id"]
        for s in SECTIONS[:-1]:
            for row in b.get(s) or []:
                if row.get("eeg_id") not in (None, src_id):
                    return JSONResponse({"error": "invalid backup file: fremde EEG"}, 400)
        inc = b.get("included") or SECTIONS
        d = app.state.eegs[eid]
        settings = copy.deepcopy(b["eeg"])
        settings["id"] = eid
        d["eeg"].update({k: v for k, v in settings.items() if k not in ("id", "organization_id")})
        restored = {}
        for s in inc:
            d[s] = [dict(r, eeg_id=eid) if "eeg_id" in r else r for r in (b.get(s) or [])]
            restored[s] = len(d[s])
        app.state.calls.append(("restore", eid, restored))
        return {"restored": restored, "skipped": [s for s in SECTIONS if s not in inc]}

    # ---- Prüfungen / Routineaufgaben -------------------------------------
    app.state.worker = {"transport_mode": "MAIL", "last_poll_at": None, "last_error": ""}
    app.state.member_list = None  # Antwort von GET /eegs/{id}/members (None = aus den Stammdaten erzeugen)

    @app.get("/api/v1/eegs/{eid}/members")
    def members(eid: str, authorization: str = Header("")):
        check(authorization)
        if app.state.member_list is not None:
            return app.state.member_list
        d = app.state.eegs[eid]
        return [{"id": m["id"], "name": m.get("name1", ""), "mitglieds_nr": str(i + 1), "status": "ACTIVE",
                 "meter_points": [{"meter_id": mp["zaehlpunkt"], "registriert_seit": "2026-01-01T00:00:00Z"}
                                  for mp in d["meter_points"] if mp["member_id"] == m["id"]]}
                for i, m in enumerate(d["members"])]
    app.state.ops = {}  # eid -> {"errors": [], "processes": [], "coverage": [], "missing": [], "runs": []}

    def ops(eid):
        return app.state.ops.setdefault(eid, {"errors": [], "processes": [], "coverage": [], "missing": [],
                                              "runs": [], "gaps": []})

    @app.get("/api/v1/eda/worker-status")
    def worker(authorization: str = Header("")):
        check(authorization)
        return app.state.worker

    @app.post("/api/v1/eegs/{eid}/eda/poll-now")
    def poll(eid: str, authorization: str = Header("")):
        check(authorization)
        app.state.calls.append(("poll", eid))
        app.state.worker["last_poll_at"] = datetime.now(timezone.utc).isoformat()
        return {"status": "ok"}

    @app.get("/api/v1/eegs/{eid}/eda/errors")
    def eda_errors(eid: str, authorization: str = Header(""), limit: int = 50):
        check(authorization)
        return ops(eid)["errors"]

    @app.get("/api/v1/eegs/{eid}/eda/processes")
    def eda_procs(eid: str, authorization: str = Header("")):
        check(authorization)
        return ops(eid)["processes"]

    @app.get("/api/v1/eegs/{eid}/gap-alerts")
    def gap_alerts(eid: str, authorization: str = Header("")):
        check(authorization)
        return ops(eid)["gaps"]

    @app.get("/api/v1/eegs/{eid}/readings/coverage")
    def coverage(eid: str, year: int = 0, authorization: str = Header("")):
        check(authorization)
        return {"year": year, "days": [d for d in ops(eid)["coverage"] if d["date"].startswith(str(year))]}

    @app.get("/api/v1/eegs/{eid}/eda/zaehlerstandsgang/fehlende-daten")
    def missing(eid: str, authorization: str = Header("")):
        check(authorization)
        items = ops(eid)["missing"]
        return {"items": items, "total_ranges": sum(len(i["missing_ranges"]) for i in items)}

    @app.post("/api/v1/eegs/{eid}/eda/zaehlerstandsgang")
    def request_pt(eid: str, body: dict, authorization: str = Header("")):
        check(authorization)
        if not app.state.eegs[eid]["eeg"].get("eda_marktpartner_id"):
            return JSONResponse({"error": "EDA Marktpartner-ID muss in den EEG-Einstellungen konfiguriert sein"}, 400)
        app.state.calls.append(("cr_req_pt", eid, body["zaehlpunkt"], body["date_from"], body["date_to"]))
        return JSONResponse({"id": str(uuid.uuid4()), "status": "pending"}, 201)

    @app.get("/api/v1/eegs/{eid}/billing/runs")
    def runs(eid: str, authorization: str = Header("")):
        check(authorization)
        return ops(eid)["runs"]

    @app.post("/api/v1/eegs/{eid}/billing/run")
    def run_billing(eid: str, body: dict, authorization: str = Header("")):
        check(authorization)
        app.state.calls.append(("billing", eid, body))
        run = {"id": str(uuid.uuid4()), "period_start": body["period_start"] + "T00:00:00+01:00",
               "period_end": body["period_end"] + "T23:59:59+01:00", "status": "draft"}
        ops(eid)["runs"].append(run)
        return {"billing_run": run, "invoices_created": 3}

    return app


def seed(app, name="EEG Test", members=3, readings=50, gid="RC100000000001"):
    eid = str(uuid.uuid4())
    eeg = {"id": eid, "name": name, "gemeinschaft_id": gid, "gemeinschaft_typ": "EEG",
           "netzbetreiber": "Wiener Netze", "energy_price": 12.5, "auto_billing_enabled": False,
           "billing_period": "monthly", "eda_marktpartner_id": "RC100000"}
    mem = [{"id": str(uuid.uuid4()), "eeg_id": eid, "name1": f"Mitglied {i}", "iban": "AT00"} for i in range(members)]
    mps = [{"id": str(uuid.uuid4()), "eeg_id": eid, "member_id": m["id"], "zaehlpunkt": f"AT00{i:029d}"}
           for i, m in enumerate(mem)]
    rd = [{"id": str(uuid.uuid4()), "meter_point_id": mps[i % len(mps)]["id"], "ts": "2026-11-01T00:00:00Z",
           "wh_total": i * 1.5, "wh_community": 1, "wh_self": 0, "source": "eda", "quality": "L0"}
          for i in range(readings)]
    app.state.eegs[eid] = {"eeg": eeg, "members": mem, "meter_points": mps,
                           "tariff_schedules": [{"id": str(uuid.uuid4()), "eeg_id": eid, "entries": [{"id": "x"}]}],
                           "billing_runs": [], "invoices": [{"id": str(uuid.uuid4()), "eeg_id": eid}],
                           "participations": [], "readings": rd}
    return eid
