"""Konfiguration der Appliance (YAML-Datei unter DATA_DIR/config.yaml).

Die Datei wird über die Weboberfläche gepflegt. Geheimnisse dürfen statt als
Klartext auch als ``${ENV_VAR}`` angegeben werden; sie werden beim Laden aus der
Umgebung aufgelöst.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", str(DATA_DIR / "config.yaml")))

ALL_SECTIONS = [
    "members", "meter_points", "tariff_schedules", "billing_runs",
    "invoices", "participations", "readings",
]


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_cron(v: str) -> str:
    from apscheduler.triggers.cron import CronTrigger
    try:
        CronTrigger.from_crontab(v)
    except Exception:
        raise ValueError(f"Zeitplan '{v}' ist ungültig")
    return v


# --------------------------------------------------------------------------- Instanzen

def env_name(*parts: str) -> str:
    """Name der Umgebungsvariable für ein Geheimnis, z. B. ("target", "nas", "password")
    -> TARGET_NAS_PASSWORD."""
    return "_".join(re.sub(r"[^A-Za-z0-9]+", "_", p).strip("_").upper() for p in parts if p)


# Geheimnisse stehen nie in der Konfigurationsdatei, sondern nur in der .env
# (Umgebung des Containers). Sie werden beim Laden anhand fester Namen eingesetzt.
SECRET = dict(default=None, exclude=True)


class ApiConfig(_Base):
    url: str = "http://127.0.0.1:8101"
    email: str = ""
    password: Optional[str] = Field(**SECRET)
    password_env: Optional[str] = Field(**SECRET)
    verify_tls: bool = True
    timeout_seconds: int = 1800

    @field_validator("url")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.rstrip("/")
        if v.endswith("/api/v1"):
            v = v[: -len("/api/v1")]
        return v


class SshConfig(_Base):
    host: str = "host.docker.internal"
    port: int = 22
    user: str = "eegbackup"
    # Standard: automatisch erzeugter Schlüssel der Appliance (DATA_DIR/ssh/id_ed25519)
    key_file: Optional[str] = None


class ComposeConfig(_Base):
    # leer = automatisch aus den Compose-Labels des laufenden Postgres-Containers
    # (z. B. /srv/eegabrechnung/app, Projekt "app")
    dir: str = ""
    # Compose-Projektname – nur nötig, wenn mehrere eegabrechnung-Installationen auf dem Host laufen
    project: Optional[str] = None
    postgres_service: str = "eegabrechnung-postgres"
    postgres_container: Optional[str] = None  # überschreibt die automatische Suche
    # Volumes: leer = alle Volumes des Compose-Projekts außer exclude_volumes
    volumes: list[str] = Field(default_factory=list)
    exclude_volumes: list[str] = Field(default_factory=lambda: ["*postgres_data"])
    helper_image: str = "postgres:16-alpine"
    config_files: list[str] = Field(default_factory=lambda: [
        ".env", "docker-compose.yaml", "docker-compose.yml", "docker-compose.override.yaml",
        "docker-compose.override.yml", "compose.override.yaml", "caddy/Caddyfile", "secrets",
    ])
    docker: str = "docker"  # z. B. "sudo docker", falls der SSH-Benutzer nicht in der docker-Gruppe ist
    # weitere Container auf demselben Rechner, die mitgesichert werden (Volumes, Mounts, Konfiguration)
    extra_containers: list[str] = Field(default_factory=list)


class InstanceConfig(_Base):
    label: str = ""          # Bezeichnung / Mandant, z. B. "EEG WiEnergy"
    # production = wird gesichert und geprüft; standby = Ziel der Replikation
    role: Literal["production", "standby"] = "production"
    api: ApiConfig
    ssh: Optional[SshConfig] = None
    # API über SSH-Tunnel erreichen (api.url ist dann die Adresse AUF dem Host, z. B. 127.0.0.1:8101)
    tunnel: bool = False
    # Zugriff auf Docker/Dateien für DB- und Datei-Backup:
    #   ssh   = per SSH auf dem Host
    #   local = Appliance läuft auf demselben Host (Docker-Socket + Compose-Verzeichnis gemountet)
    #   none  = kein Host-Zugriff (nur EEG-Export über die API)
    host_access: Literal["ssh", "local", "none"] = "none"
    compose: ComposeConfig = Field(default_factory=ComposeConfig)

    @model_validator(mode="after")
    def _check(self):
        if (self.tunnel or self.host_access == "ssh") and self.ssh is None:
            raise ValueError("tunnel/host_access=ssh benötigt einen ssh-Block")
        return self

    def api_target(self) -> tuple[str, int]:
        u = urlparse(self.api.url)
        return u.hostname or "127.0.0.1", u.port or (443 if u.scheme == "https" else 80)


# --------------------------------------------------------------------------- Backup-Ziele

class Retention(_Base):
    daily: int = 7
    weekly: int = 4
    monthly: int = 12
    yearly: int = 0
    # mindestens so viele der neuesten Sicherungen immer behalten
    keep_last: int = 3


class TargetConfig(_Base):
    name: str
    type: Literal["local", "sftp", "smb", "s3"]
    enabled: bool = True
    path: str = "eegabrechnung-backup"
    # sftp / smb
    host: Optional[str] = None
    port: Optional[int] = None
    user: Optional[str] = None
    password: Optional[str] = Field(**SECRET)   # TARGET_<NAME>_PASSWORD
    key_file: Optional[str] = None  # sftp; Standard: Appliance-Schlüssel, wenn kein Passwort
    share: Optional[str] = None     # smb
    domain: Optional[str] = None    # smb
    # s3
    provider: str = "Other"         # rclone-Provider: AWS, Minio, Other, …
    endpoint: Optional[str] = None
    region: Optional[str] = None
    bucket: Optional[str] = None
    access_key_id: Optional[str] = None
    secret_access_key: Optional[str] = Field(**SECRET)  # TARGET_<NAME>_SECRET_KEY
    # optional: clientseitige Verschlüsselung (rclone crypt) mit BACKUP_ENCRYPT_PASSWORD
    encrypt: bool = False
    encrypt_password: Optional[str] = Field(**SECRET)
    encrypt_salt: Optional[str] = Field(**SECRET)      # BACKUP_ENCRYPT_SALT (optional)
    retention: Optional[Retention] = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", v):
            raise ValueError("Zielname nur aus Buchstaben, Ziffern, _ und -")
        return v

    @model_validator(mode="after")
    def _check(self):
        need = {"sftp": ["host", "user"], "smb": ["host", "user", "share"],
                "s3": ["bucket", "access_key_id"], "local": ["path"]}[self.type]
        missing = [f for f in need if not getattr(self, f)]
        if missing:
            raise ValueError(f"Ziel {self.name}: fehlende Felder {missing}")
        return self


# --------------------------------------------------------------------------- Jobs

class EegSelection(_Base):
    # leer = alle EEGs, die der Benutzer sieht
    include: list[str] = Field(default_factory=list)  # IDs oder Namen
    exclude: list[str] = Field(default_factory=list)

    def matches(self, eeg_id: str, name: str) -> bool:
        if self.include and eeg_id not in self.include and name not in self.include:
            return False
        return eeg_id not in self.exclude and name not in self.exclude


class Toggle(_Base):
    enabled: bool = True


class BackupConfig(_Base):
    enabled: bool = True
    schedule: str = "15 2 * * *"
    _sched = field_validator("schedule")(classmethod(lambda cls, v: _check_cron(v)))
    # Produktiv-Instanzen, die gesichert werden (leer = alle mit Rolle "production")
    sources: list[str] = Field(default_factory=list)
    eegs: EegSelection = Field(default_factory=EegSelection)
    eeg_export: Toggle = Field(default_factory=Toggle)
    database: Toggle = Field(default_factory=Toggle)
    files: Toggle = Field(default_factory=Toggle)
    app_config: Toggle = Field(default_factory=Toggle)
    retention: Retention = Field(default_factory=Retention)
    targets: list[TargetConfig] = Field(default_factory=list)


class EegMapping(_Base):
    source_id: str
    target_id: str


class ReplicationJob(_Base):
    source: str
    target: str


class ReplicationConfig(_Base):
    enabled: bool = False
    schedule: str = "0 */6 * * *"
    _sched = field_validator("schedule")(classmethod(lambda cls, v: _check_cron(v)))
    # je Produktiv-Instanz ein Standby-Ziel
    jobs: list[ReplicationJob] = Field(default_factory=list)
    eegs: EegSelection = Field(default_factory=EegSelection)
    sections: list[str] = Field(default_factory=lambda: list(ALL_SECTIONS))
    # fehlende EEG in der Standby-Instanz automatisch anlegen
    auto_create: bool = True
    # vorhandene Standby-EEG mit gleichem Namen verwenden, wenn noch kein Mapping existiert
    match_by_name: bool = True
    mappings: list[EegMapping] = Field(default_factory=list)
    # eegabrechnung nimmt Restore-Dateien bis 256 MB an
    max_upload_mb: int = 250
    # zu große Exporte: "fail" oder "without_readings" (Messwerte in der Standby bleiben dann alt)
    oversize: Literal["fail", "without_readings"] = "fail"

    @field_validator("sections")
    @classmethod
    def _sections(cls, v: list[str]) -> list[str]:
        bad = [s for s in v if s not in ALL_SECTIONS]
        if bad:
            raise ValueError(f"unbekannte Bereiche: {bad}")
        if not v:
            raise ValueError("mindestens ein Bereich")
        return v


class EmailConfig(_Base):
    host: str
    port: int = 587
    starttls: bool = True
    ssl: bool = False
    user: Optional[str] = None
    password: Optional[str] = Field(**SECRET)   # SMTP_PASSWORD
    sender: str
    to: list[str]


class NotifyConfig(_Base):
    # "on" wäre in YAML ein Boolean, daher "send"
    send: Literal["failure", "always", "never"] = "failure"
    email: Optional[EmailConfig] = None
    webhook_url: Optional[str] = None
    # z. B. https://hc-ping.com/<uuid> – wird bei Erfolg aufgerufen, bei Fehler mit /fail
    healthcheck_url: Optional[str] = None


class WebsiteConfig(_Base):
    name: str
    label: str = ""
    enabled: bool = True
    protocol: Literal["ftp", "ftps", "ftps-implicit", "sftp"] = "ftps"
    host: str = ""
    port: Optional[int] = None
    user: str = ""
    password: Optional[str] = Field(**SECRET)   # WEBSITE_<NAME>_PASSWORD
    key_file: Optional[str] = None      # nur sftp; ohne Passwort: Appliance-Schlüssel
    path: str = "/"                     # Wurzel der Website auf dem Server, z. B. /htdocs
    exclude: list[str] = Field(default_factory=list)  # rclone-Muster, z. B. "cache/**"
    insecure_tls: bool = False          # FTPS mit selbstsigniertem Zertifikat
    # Sicherung gilt als fehlgeschlagen, wenn weniger Dateien als dieser Anteil des
    # letzten Stands gefunden werden (Schutz vor falschem Pfad / leerem Server)
    min_file_ratio: float = 0.5

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", v):
            raise ValueError("Website-Name nur aus Buchstaben, Ziffern, _ und -")
        return v


class WebsitesConfig(_Base):
    enabled: bool = False
    schedule: str = "45 3 * * *"
    _sched = field_validator("schedule")(classmethod(lambda cls, v: _check_cron(v)))
    retention: Retention = Field(default_factory=lambda: Retention(keep_last=3, daily=7, weekly=4, monthly=6, yearly=0))
    upload_to_targets: bool = True      # Stände zusätzlich auf die Backup-Ziele kopieren
    sites: list[WebsiteConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self):
        names = [s.name for s in self.sites]
        if len(names) != len(set(names)):
            raise ValueError("Website-Namen müssen eindeutig sein")
        return self

    def get(self, name: str) -> "WebsiteConfig":
        for s in self.sites:
            if s.name == name:
                return s
        raise KeyError(f"Website '{name}' nicht konfiguriert")


class ChecksConfig(_Base):
    """Prüfungen der eegabrechnung-Instanz und Routineaufgaben."""
    enabled: bool = True
    schedule: str = "30 6 * * *"
    _sched = field_validator("schedule")(classmethod(lambda cls, v: _check_cron(v)))
    # geprüfte Instanzen (leer = alle Produktiv-Instanzen)
    instances: list[str] = Field(default_factory=list)
    eegs: EegSelection = Field(default_factory=EegSelection)
    members_check: bool = True              # Mitglieder & Zählpunkte auswerten
    # Schwellen
    eda_worker_max_age_hours: int = 3
    readings_max_age_days: int = 3
    issue_lookback_days: int = 30
    disk_warn_percent: int = 85
    backup_max_age_hours: int = 30
    # Routineaufgaben
    auto_poll_eda: bool = True              # vor den Prüfungen EDA-Postfach abrufen
    auto_request_missing: bool = False      # fehlende Messdaten beim Netzbetreiber anfordern
    request_lookback_days: int = 60
    request_min_age_days: int = 3           # jüngere Lücken nicht anfordern (Daten kommen oft verzögert)
    request_chunk_days: int = 7
    request_max_per_run: int = 20
    request_cooldown_days: int = 7          # denselben Zählpunkt nicht öfter anfordern
    auto_billing_draft: bool = False        # Abrechnungsentwurf für die Vorperiode anlegen, wenn Daten vollständig


class BrandingConfig(_Base):
    """Name neben dem Logo oben links (das Logo selbst: Datei mark.png im Datenverzeichnis).
    Fußzeile und Copyright-Hinweise sind fest und nicht konfigurierbar."""
    name: str = "EEG WiEnergy"


class AppConfig(_Base):
    timezone: str = "Europe/Vienna"
    instances: dict[str, InstanceConfig]
    backup: BackupConfig = Field(default_factory=BackupConfig)
    replication: ReplicationConfig = Field(default_factory=ReplicationConfig)
    websites: WebsitesConfig = Field(default_factory=WebsitesConfig)
    checks: ChecksConfig = Field(default_factory=ChecksConfig)
    notifications: NotifyConfig = Field(default_factory=NotifyConfig)
    branding: BrandingConfig = Field(default_factory=BrandingConfig)

    @field_validator("instances")
    @classmethod
    def _keys(cls, v: dict) -> dict:
        if not v:
            raise ValueError("mindestens eine eegabrechnung-Instanz")
        for k in v:
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", k):
                raise ValueError(f"Kurzname '{k}': nur Kleinbuchstaben, Ziffern, - und _")
        return v

    @property
    def production(self) -> list[str]:
        return [k for k, i in self.instances.items() if i.role == "production"]

    @property
    def backup_sources(self) -> list[str]:
        return self.backup.sources or self.production

    @property
    def check_instances(self) -> list[str]:
        return self.checks.instances or self.production

    def label(self, key: str) -> str:
        i = self.instances.get(key)
        return (i.label or key) if i else key

    @model_validator(mode="after")
    def _check(self):
        for k in self.backup.sources + self.checks.instances:
            if k not in self.instances:
                raise ValueError(f"Instanz '{k}' ist nicht angelegt")
        seen = set()
        for j in self.replication.jobs:
            for k in (j.source, j.target):
                if k not in self.instances:
                    raise ValueError(f"Standby-Abrechnung: Instanz '{k}' ist nicht angelegt")
            if j.source == j.target:
                raise ValueError("Standby-Abrechnung: Quelle und Ziel dürfen nicht gleich sein")
            if (j.source, j.target) in seen:
                raise ValueError(f"Standby-Abrechnung {j.source} → {j.target} doppelt")
            seen.add((j.source, j.target))
            s, t = self.instances[j.source], self.instances[j.target]
            if (s.api.url == t.api.url and not s.tunnel and not t.tunnel) or (
                s.tunnel and t.tunnel and s.ssh and t.ssh and s.ssh.host == t.ssh.host
                and s.api.url == t.api.url
            ):
                raise ValueError(f"Standby-Abrechnung: {j.source} und {j.target} zeigen auf dieselbe Instanz")
        names = [t.name for t in self.backup.targets]
        if len(names) != len(set(names)):
            raise ValueError("Zielnamen müssen eindeutig sein")
        self._fill_secrets()
        return self

    def _fill_secrets(self):
        env = os.environ.get
        for key, inst in self.instances.items():
            inst.api.password_env = env_name(key, "api", "password")
            inst.api.password = env(inst.api.password_env) or None
        enc, salt = env("BACKUP_ENCRYPT_PASSWORD") or None, env("BACKUP_ENCRYPT_SALT") or None
        for t in self.backup.targets:
            t.password = env(env_name("target", t.name, "password")) or None
            t.secret_access_key = env(env_name("target", t.name, "secret_key")) or None
            t.encrypt_password = enc if t.encrypt else None
            t.encrypt_salt = salt if t.encrypt else None
        for w in self.websites.sites:
            w.password = env(env_name("website", w.name, "password")) or None
        if self.notifications.email:
            self.notifications.email.password = env("SMTP_PASSWORD") or None

    def secrets(self) -> list[dict]:
        """Benötigte Einträge in der .env und ob sie gesetzt sind (ohne Werte)."""
        out = []

        def add(var, purpose, required=True):
            out.append({"var": var, "purpose": purpose, "set": bool(os.environ.get(var)),
                        "required": required})
        used = set(self.backup_sources) | set(self.check_instances)
        if self.replication.enabled:
            used |= {j.target for j in self.replication.jobs} | {j.source for j in self.replication.jobs}
        for key, inst in self.instances.items():
            if key not in used:
                continue
            add(env_name(key, "api", "password"), f"Passwort von {inst.api.email or 'API-Benutzer'} ({inst.label or key})")
        for t in self.backup.targets:
            if t.type in ("sftp", "smb"):
                add(env_name("target", t.name, "password"), f"Passwort Speicherort {t.name}",
                    required=t.type == "smb")
            if t.type == "s3":
                add(env_name("target", t.name, "secret_key"), f"Secret Key Speicherort {t.name}")
        if any(t.encrypt for t in self.backup.targets):
            add("BACKUP_ENCRYPT_PASSWORD", "Verschlüsselungspasswort der Sicherungen")
        if self.websites.enabled or self.websites.sites:
            for w in self.websites.sites:
                add(env_name("website", w.name, "password"), f"Passwort Website {w.label or w.name}",
                    required=w.protocol != "sftp")
        if self.notifications.email:
            add("SMTP_PASSWORD", "Passwort des Mail-Kontos", required=bool(self.notifications.email.user))
        return out


_ENV_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")


def _resolve_env(obj):
    if isinstance(obj, dict):
        return {k: _resolve_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env(v) for v in obj]
    if isinstance(obj, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), obj)
    return obj


def strip_secrets(raw: dict) -> list[str]:
    """Entfernt Passwörter aus einer (alten) Konfiguration. Gibt die Fundstellen zurück."""
    found = []

    def pop(d, key, where):
        if isinstance(d, dict) and key in d:
            d.pop(key)
            found.append(where)
    for k, inst in (raw.get("instances") or {}).items():
        pop((inst or {}).get("api"), "password", f"instances.{k}.api.password")
    for t in (raw.get("backup") or {}).get("targets") or []:
        if isinstance(t, dict) and t.get("encrypt_password"):
            t["encrypt"] = True
        for f in ("password", "secret_access_key", "encrypt_password", "encrypt_salt"):
            pop(t, f, f"backup.targets.{(t or {}).get('name')}.{f}")
    for w in (raw.get("websites") or {}).get("sites") or []:
        pop(w, "password", f"websites.{(w or {}).get('name')}.password")
    pop((raw.get("notifications") or {}).get("email"), "password", "notifications.email.password")
    return found


def migrate(raw: dict) -> None:
    """Ältere Konfigurationen (eine Quelle, ein Standby) auf mehrere Instanzen umstellen."""
    b, r, c = raw.get("backup"), raw.get("replication"), raw.get("checks")
    inst = raw.get("instances") or {}
    if isinstance(b, dict) and "source" in b:
        src = b.pop("source")
        b.setdefault("sources", [src] if src else [])
    if isinstance(r, dict) and "jobs" not in r and "source" not in r and "target" not in r \
            and "primary" in inst and "standby" in inst:
        r["jobs"] = [{"source": "primary", "target": "standby"}]  # früherer Standard
    if isinstance(r, dict) and ("source" in r or "target" in r):
        src, tgt = r.pop("source", "primary"), r.pop("target", "standby")
        if "jobs" not in r and src in inst and tgt in inst:
            r["jobs"] = [{"source": src, "target": tgt}]
        if isinstance(inst.get(tgt), dict):
            inst[tgt].setdefault("role", "standby")
    if isinstance(c, dict) and "instance" in c:
        k = c.pop("instance")
        c.setdefault("instances", [k] if k else [])
    # frühere Standby-Instanz ohne Rolle
    if isinstance(inst.get("standby"), dict):
        inst["standby"].setdefault("role", "standby")


def config_from_dict(raw: dict) -> AppConfig:
    if not isinstance(raw, dict):
        raise ValueError("Konfiguration muss ein YAML-Objekt sein")
    strip_secrets(raw)
    migrate(raw)
    for _i in (raw.get("instances") or {}).values():  # früherer Standard /srv/eegabrechnung -> automatisch erkennen
        _c = (_i or {}).get("compose")
        if isinstance(_c, dict) and _c.get("dir") in ("/srv/eegabrechnung", "/opt/eegabrechnung"):
            _c["dir"] = ""
    if isinstance(raw.get("branding"), dict):  # frühere Felder, jetzt fest in der Fußzeile
        for k in ("email", "website", "copyright"):
            raw["branding"].pop(k, None)
    return AppConfig.model_validate(_resolve_env(raw))


def parse_config(text: str) -> AppConfig:
    return config_from_dict(yaml.safe_load(text) or {})


def dump_config(cfg: AppConfig) -> str:
    data = cfg.model_dump(mode="json", exclude_none=True)
    head = ("# eegabrechnung-backup – wird über die Weboberfläche gepflegt.\n"
            "# Passwörter stehen NICHT hier, sondern in der .env (siehe Konfigurationsseite).\n")
    return head + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)


def load_config() -> AppConfig:
    return parse_config(CONFIG_PATH.read_text(encoding="utf-8"))


def read_config_text() -> str:
    if CONFIG_PATH.exists():
        return CONFIG_PATH.read_text(encoding="utf-8")
    example = Path(__file__).resolve().parent.parent / "config.example.yaml"
    return example.read_text(encoding="utf-8") if example.exists() else ""


def _write(text: str):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)


def save_config_text(text: str) -> AppConfig:
    """Speichert YAML (Expertenansicht). Enthaltene Passwörter werden verworfen."""
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise ValueError("Konfiguration muss ein YAML-Objekt sein")
    removed = strip_secrets(raw)
    cfg = config_from_dict(raw)  # wirft bei Fehlern, dann wird nichts gespeichert
    _write(dump_config(cfg) if removed else text)
    return cfg


def save_config_dict(raw: dict) -> AppConfig:
    """Speichert die Konfiguration aus dem Formular."""
    cfg = config_from_dict(raw)
    _write(dump_config(cfg))
    return cfg


def default_config() -> AppConfig:
    example = Path(__file__).resolve().parent.parent / "config.example.yaml"
    return parse_config(example.read_text(encoding="utf-8"))
