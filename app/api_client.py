"""Client für die REST-API von eegabrechnung (Login, EEG-Liste, Export, Restore)."""
from __future__ import annotations

import gzip
import hashlib
import shutil
from pathlib import Path
from typing import Optional

import httpx

from .config import ALL_SECTIONS, ApiConfig

try:
    import ijson  # type: ignore
except ImportError:  # pragma: no cover
    ijson = None


class ApiError(RuntimeError):
    pass


def _err(resp: httpx.Response) -> str:
    try:
        return resp.json().get("error") or resp.text
    except Exception:
        return resp.text[:500]


class EegApi:
    def __init__(self, base_url: str, cfg: ApiConfig):
        self.base = base_url.rstrip("/") + "/api/v1"
        self.cfg = cfg
        self.client = httpx.Client(
            verify=cfg.verify_tls,
            timeout=httpx.Timeout(cfg.timeout_seconds, connect=20),
            trust_env=False,  # Proxy-Variablen der Umgebung nicht für interne Adressen nutzen
        )
        self.token: Optional[str] = None

    def __enter__(self):
        self.login()
        return self

    def __exit__(self, *a):
        self.client.close()

    @property
    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    def login(self):
        if not self.cfg.password:
            raise ApiError(f"Passwort für {self.cfg.email or 'den API-Benutzer'} fehlt: "
                           f"{self.cfg.password_env or 'API-Passwort'} in der .env eintragen "
                           "und den Container neu starten (docker compose up -d)")
        r = self.client.post(f"{self.base}/auth/login",
                             json={"email": self.cfg.email, "password": self.cfg.password})
        if r.status_code != 200:
            raise ApiError(f"Login als {self.cfg.email} fehlgeschlagen ({r.status_code}): {_err(r)}")
        self.token = r.json().get("token")
        if not self.token:
            raise ApiError("Login-Antwort enthält kein Token")

    def get(self, path: str, params: Optional[dict] = None):
        """GET auf /api/v1/<path>; gibt (Status, JSON oder Text) zurück."""
        r = self.client.get(f"{self.base}/{path.lstrip('/')}", headers=self._h, params=params)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, r.text

    def post(self, path: str, body: Optional[dict] = None):
        r = self.client.post(f"{self.base}/{path.lstrip('/')}", headers=self._h, json=body or {})
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, r.text

    def list_eegs(self) -> list[dict]:
        r = self.client.get(f"{self.base}/eegs", headers=self._h)
        if r.status_code != 200:
            raise ApiError(f"EEG-Liste ({r.status_code}): {_err(r)}")
        data = r.json()
        return data if isinstance(data, list) else data.get("eegs", [])

    def get_eeg(self, eeg_id: str) -> Optional[dict]:
        r = self.client.get(f"{self.base}/eegs/{eeg_id}", headers=self._h)
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise ApiError(f"EEG {eeg_id} ({r.status_code}): {_err(r)}")
        return r.json()

    def create_eeg(self, src: dict) -> dict:
        """Legt eine leere EEG mit den Pflichtfeldern an. Alle übrigen Einstellungen
        (Preise, Rechnungsnummern, SEPA, …) überträgt danach der Restore. Bewusst NICHT
        übernommen: Auto-Abrechnung, Zugangsdaten, Mailversand – die Standby soll nichts
        selbstständig verschicken."""
        body = {k: src.get(k) for k in ("name", "display_name", "gemeinschaft_id",
                                        "gemeinschaft_typ", "netzbetreiber") if src.get(k) is not None}
        r = self.client.post(f"{self.base}/eegs", headers=self._h, json=body)
        if r.status_code not in (200, 201):
            raise ApiError(f"EEG anlegen ({r.status_code}): {_err(r)}")
        return r.json()

    def export(self, eeg_id: str, dest_gz: Path, sections: Optional[list[str]] = None) -> dict:
        """Lädt den JSON-Export einer EEG gestreamt herunter und speichert ihn gzip-komprimiert.

        Gibt Größe, SHA-256 (der .gz-Datei) und Anzahl je Bereich zurück."""
        params = {}
        if sections and set(sections) != set(ALL_SECTIONS):
            params["sections"] = ",".join(sections)
        dest_gz.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest_gz.with_name(dest_gz.name + ".part")
        raw_bytes = 0
        tail = b""
        try:
            with self.client.stream("GET", f"{self.base}/eegs/{eeg_id}/backup",
                                    headers=self._h, params=params) as r:
                if r.status_code != 200:
                    r.read()
                    raise ApiError(f"Export {eeg_id} ({r.status_code}): {_err(r)}")
                with gzip.open(tmp, "wb", compresslevel=6) as gz:
                    for chunk in r.iter_bytes(1 << 20):
                        gz.write(chunk)
                        raw_bytes += len(chunk)
                        tail = (tail + chunk)[-16:]
        except httpx.HTTPError as e:
            tmp.unlink(missing_ok=True)
            raise ApiError(f"Export {eeg_id} abgebrochen: {e}") from e
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        if not tail.rstrip().endswith(b"]}"):
            tmp.unlink(missing_ok=True)
            raise ApiError(f"Export {eeg_id} unvollständig (Dateiende fehlt)")
        tmp.replace(dest_gz)
        info = {"bytes": raw_bytes, "gz_bytes": dest_gz.stat().st_size, "sha256": sha256(dest_gz)}
        info["counts"] = count_sections(dest_gz)
        return info

    def restore(self, eeg_id: str, json_path: Path) -> dict:
        """Spielt eine (unkomprimierte) Export-Datei in die EEG eeg_id ein."""
        with open(json_path, "rb") as f:
            r = self.client.post(
                f"{self.base}/eegs/{eeg_id}/restore", headers=self._h,
                files={"file": (json_path.name, f, "application/json")},
            )
        if r.status_code != 200:
            raise ApiError(f"Restore in {eeg_id} ({r.status_code}): {_err(r)}")
        return r.json()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def gunzip_to(src_gz: Path, dest: Path) -> Path:
    with gzip.open(src_gz, "rb") as i, open(dest, "wb") as o:
        shutil.copyfileobj(i, o, 1 << 20)
    return dest


def count_sections(path: Path) -> dict:
    """Zählt Einträge je Bereich (streamend, auch bei Millionen Messwerten) und prüft
    dabei, dass die Datei gültiges JSON ist."""
    opener = gzip.open if path.suffix == ".gz" else open
    counts = {s: 0 for s in ALL_SECTIONS}
    meta: dict = {}
    with opener(path, "rb") as f:
        if ijson is None:  # pragma: no cover - Fallback ohne ijson
            import json
            doc = json.load(f)
            for s in ALL_SECTIONS:
                counts[s] = len(doc.get(s) or [])
            meta = {"version": doc.get("version"), "eeg_name": (doc.get("eeg") or {}).get("name"),
                    "included": doc.get("included")}
        else:
            for prefix, event, value in ijson.parse(f):
                if event == "start_map" and prefix.endswith(".item"):
                    sec = prefix[: -len(".item")]
                    if sec in counts:
                        counts[sec] += 1
                elif prefix == "version" and event == "string":
                    meta["version"] = value
                elif prefix == "eeg.name" and event == "string":
                    meta["eeg_name"] = value
                elif prefix == "included.item" and event == "string":
                    meta.setdefault("included", []).append(value)
    counts["_meta"] = meta
    return counts
