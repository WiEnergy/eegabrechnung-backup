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


# --------------------------------------------------------------------------- Instanzen

class ApiConfig(_Base):
    url: str = "http://127.0.0.1:8101"
    email: str
    password: str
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
    host: str
    port: int = 22
    user: str
    # Standard: automatisch erzeugter Schlüssel der Appliance (DATA_DIR/ssh/id_ed25519)
    key_file: Optional[str] = None


class ComposeConfig(_Base):
    dir: str = "/srv/eegabrechnung"
    # Compose-Projektname (Standard: Verzeichnisname). Damit werden Postgres-Container
    # und Volumes über die Compose-Labels automatisch gefunden.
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

    @property
    def project_name(self) -> str:
        return self.project or Path(self.dir.rstrip("/")).name


class InstanceConfig(_Base):
    label: str = ""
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
    password: Optional[str] = None
    key_file: Optional[str] = None  # sftp; Standard: Appliance-Schlüssel, wenn kein Passwort
    share: Optional[str] = None     # smb
    domain: Optional[str] = None    # smb
    # s3
    provider: str = "Other"         # rclone-Provider: AWS, Minio, Other, …
    endpoint: Optional[str] = None
    region: Optional[str] = None
    bucket: Optional[str] = None
    access_key_id: Optional[str] = None
    secret_access_key: Optional[str] = None
    # optional: clientseitige Verschlüsselung (rclone crypt)
    encrypt_password: Optional[str] = None
    encrypt_salt: Optional[str] = None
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
                "s3": ["bucket", "access_key_id", "secret_access_key"], "local": []}[self.type]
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
    source: str = "primary"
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


class ReplicationConfig(_Base):
    enabled: bool = False
    schedule: str = "0 */6 * * *"
    source: str = "primary"
    target: str = "standby"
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
    password: Optional[str] = None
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
    host: str
    port: Optional[int] = None
    user: str
    password: Optional[str] = None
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


class AppConfig(_Base):
    timezone: str = "Europe/Vienna"
    instances: dict[str, InstanceConfig]
    backup: BackupConfig = Field(default_factory=BackupConfig)
    replication: ReplicationConfig = Field(default_factory=ReplicationConfig)
    websites: WebsitesConfig = Field(default_factory=WebsitesConfig)
    notifications: NotifyConfig = Field(default_factory=NotifyConfig)

    @model_validator(mode="after")
    def _check(self):
        if self.backup.source not in self.instances:
            raise ValueError(f"backup.source '{self.backup.source}' ist keine Instanz")
        r = self.replication
        if r.enabled:
            for k in (r.source, r.target):
                if k not in self.instances:
                    raise ValueError(f"replication: Instanz '{k}' fehlt")
            if r.source == r.target:
                raise ValueError("replication: Quelle und Ziel dürfen nicht gleich sein")
            s, t = self.instances[r.source], self.instances[r.target]
            if (s.api.url == t.api.url and not s.tunnel and not t.tunnel) or (
                s.tunnel and t.tunnel and s.ssh and t.ssh and s.ssh.host == t.ssh.host
                and s.api.url == t.api.url
            ):
                raise ValueError("replication: Quelle und Ziel zeigen auf dieselbe Instanz")
        names = [t.name for t in self.backup.targets]
        if len(names) != len(set(names)):
            raise ValueError("Zielnamen müssen eindeutig sein")
        return self


_ENV_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")


def _resolve_env(obj):
    if isinstance(obj, dict):
        return {k: _resolve_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_env(v) for v in obj]
    if isinstance(obj, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), obj)
    return obj


def parse_config(text: str) -> AppConfig:
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        raise ValueError("Konfiguration muss ein YAML-Objekt sein")
    return AppConfig.model_validate(_resolve_env(raw))


def load_config() -> AppConfig:
    return parse_config(CONFIG_PATH.read_text(encoding="utf-8"))


def read_config_text() -> str:
    if CONFIG_PATH.exists():
        return CONFIG_PATH.read_text(encoding="utf-8")
    example = Path(__file__).resolve().parent.parent / "config.example.yaml"
    return example.read_text(encoding="utf-8") if example.exists() else ""


def save_config_text(text: str) -> AppConfig:
    cfg = parse_config(text)  # wirft bei Fehlern, dann wird nichts gespeichert
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)
    return cfg
