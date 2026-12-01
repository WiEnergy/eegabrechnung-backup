"""Host-seitige Sicherungen einer eegabrechnung-Installation über Docker:
Datenbank (pg_dump), Docker-Volumes (Rechnungs-PDFs, Dokumente, …) und
Konfigurationsdateien (.env, Compose-Dateien, Caddyfile)."""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path

from .config import DATA_DIR, InstanceConfig
from .remote import Executor, RemoteError, q


LABEL_PROJECT = "com.docker.compose.project"
LABEL_DIR = "com.docker.compose.project.working_dir"
LABEL_SERVICE = "com.docker.compose.service"


def _slug(path: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in path.strip("/")) or "root"


class HostOps:
    """Findet die eegabrechnung-Installation über die Docker-Compose-Labels des Postgres-
    Containers: Projektname, Compose-Verzeichnis (z. B. /srv/eegabrechnung/app) und
    Container-Name müssen nicht konfiguriert werden."""

    def __init__(self, inst: InstanceConfig):
        self.inst = inst
        self.c = inst.compose
        self.x = Executor(inst)
        self.docker = self.c.docker
        self._disc: dict | None = None

    # -------------------------------------------------------------- Erkennung
    def discover(self) -> dict:
        if self._disc is not None:
            return self._disc
        fmt = "{{.Label \"%s\"}}|{{.Label \"%s\"}}|{{.Names}}" % (LABEL_PROJECT, LABEL_DIR)
        flt = f"--filter label={LABEL_SERVICE}={q(self.c.postgres_service)}"
        if self.c.project:
            flt += f" --filter label={LABEL_PROJECT}={q(self.c.project)}"
        rows = []
        for line in self.x.run(f"{self.docker} ps {flt} --format {q(fmt)}").splitlines():
            parts = line.strip().split("|")
            if len(parts) == 3 and parts[2]:
                rows.append({"project": parts[0], "dir": parts[1], "postgres": parts[2]})
        if self.c.postgres_container:
            rows = [r for r in rows if r["postgres"] == self.c.postgres_container] or \
                [{"project": self.c.project or "", "dir": self.c.dir, "postgres": self.c.postgres_container}]
        if len(rows) != 1:
            raise RemoteError(
                f"eegabrechnung nicht eindeutig gefunden (Container mit Service {self.c.postgres_service}): "
                f"{[r['postgres'] for r in rows] or 'keiner läuft'} – unter Erweitert das Compose-Projekt angeben")
        d = rows[0]
        if not d["dir"]:  # Docker-Angabe gilt, eingetragenes Verzeichnis nur als Ersatz
            d["dir"] = self.c.dir
        if not d["dir"]:
            raise RemoteError("Compose-Verzeichnis nicht erkennbar – bitte das Verzeichnis von eegabrechnung angeben")
        self._disc = d
        return d

    @property
    def project(self) -> str:
        return self.discover()["project"]

    @property
    def compose_dir(self) -> str:
        return self.discover()["dir"]

    def postgres_container(self) -> str:
        return self.discover()["postgres"]

    def volumes(self) -> list[str]:
        """Daten der Installation: Docker-Volumes und beschreibbare Verzeichnis-Mounts aller
        Container des Projekts – ohne Postgres-Datenverzeichnis (dafür gibt es pg_dump),
        ohne Docker-Socket und ohne schreibgeschützte Konfigurations-Mounts."""
        if self.c.volumes:
            vols = list(self.c.volumes)
        else:
            fmt = ('{{$n := .Name}}{{range .Mounts}}{{$n}}|{{.Type}}|{{if .Name}}{{.Name}}{{else}}{{.Source}}{{end}}'
                   '|{{.Destination}}|{{.RW}}\n{{end}}')
            out = self.x.run(
                f"{self.docker} inspect --format {q(fmt)} "
                f"$({self.docker} ps -aq --filter label={LABEL_PROJECT}={q(self.project)})", check=False)
            vols = []
            for line in out.splitlines():
                parts = line.strip().split("|")
                if len(parts) != 5:
                    continue
                cont, typ, src, dest, rw = parts
                if typ not in ("volume", "bind") or not src:
                    continue
                if dest.startswith("/var/lib/postgresql") or "docker.sock" in src:
                    continue
                if typ == "bind" and rw != "true":
                    continue
                vols.append(src)
            vols = list(dict.fromkeys(vols))
        return [v for v in vols if not any(fnmatch.fnmatch(v, p) for p in self.c.exclude_volumes)]

    def app_version(self) -> str:
        try:
            d = self.compose_dir
        except Exception:
            return "unbekannt"
        out = self.x.run(f"cd {q(d)} && (git rev-parse --short HEAD 2>/dev/null || echo unbekannt)", check=False)
        return out.strip() or "unbekannt"

    def probe(self) -> dict:
        """Verbindungstest für die Weboberfläche."""
        d = self.discover()
        return {
            "postgres_container": d["postgres"], "project": d["project"], "dir": d["dir"],
            "volumes": self.volumes(), "app_version": self.app_version(),
        }

    # -------------------------------------------------------------- Sicherungen
    def dump_database(self, dest: Path) -> int:
        pg = self.postgres_container()
        # Benutzer und DB-Name aus der Umgebung des Containers -> keine Zugangsdaten nötig
        inner = 'pg_dump -U "$POSTGRES_USER" -Fc --no-owner "$POSTGRES_DB"'
        size = self.x.run_to_file(f"{self.docker} exec {q(pg)} sh -c {q(inner)}", dest)
        if size < 1024:
            raise RemoteError(f"Datenbank-Dump verdächtig klein ({size} Bytes)")
        return size

    def database_stats(self) -> dict:
        pg = self.postgres_container()
        sql = ("SELECT (SELECT count(*) FROM eegs), (SELECT count(*) FROM members), "
               "(SELECT count(*) FROM invoices), (SELECT count(*) FROM energy_readings), "
               "(SELECT coalesce(max(version)::text,'') FROM schema_migrations)")
        inner = f'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -F "|" -c {q(sql)}'
        out = self.x.run(f"{self.docker} exec {q(pg)} sh -c {q(inner)}", check=False).strip()
        parts = out.split("|")
        if len(parts) != 5:
            return {}
        keys = ["eegs", "members", "invoices", "energy_readings", "schema_version"]
        return dict(zip(keys, parts))

    @staticmethod
    def archive_name(volume: str) -> str:
        return volume if not volume.startswith("/") else "pfad_" + _slug(volume)

    def archive_volume(self, volume: str, dest: Path) -> int:
        """Volume oder Host-Verzeichnis über einen Hilfscontainer (läuft mit den Rechten von
        Docker, daher auch für Verzeichnisse, die dem Backup-Benutzer nicht gehören)."""
        inner = "if [ -d /v ]; then tar czf - -C /v .; else tar czf - -C / v; fi"
        cmd = (f"{self.docker} run --rm --network none -v {q(volume)}:/v:ro "
               f"--entrypoint sh {q(self.c.helper_image)} -c {q(inner)}")
        return self.x.run_to_file(cmd, dest)

    def archive_config(self, dest: Path) -> int:
        files = " ".join(q(f) for f in self.c.config_files)
        cmd = (f"cd {q(self.compose_dir)} && L=''; for f in {files}; do [ -e \"$f\" ] && L=\"$L $f\"; done; "
               "[ -n \"$L\" ] || { echo 'keine Konfigurationsdateien gefunden' >&2; exit 3; }; "
               "tar czf - $L")
        try:
            return self.x.run_to_file(cmd, dest)
        except RemoteError as e:
            if "Permission denied" in str(e) or "Keine Berechtigung" in str(e):
                # .env ist oft nur für root lesbar -> über Docker lesen
                inner = (f"cd /c && L=''; for f in {files}; do [ -e \"$f\" ] && L=\"$L $f\"; done; tar czf - $L")
                cmd = (f"{self.docker} run --rm --network none -v {q(self.compose_dir)}:/c:ro "
                       f"--entrypoint sh {q(self.c.helper_image)} -c {q(inner)}")
                return self.x.run_to_file(cmd, dest)
            raise


def same_filesystem_warning(inst: InstanceConfig) -> str | None:
    """Bei host_access=local: warnt, wenn die Sicherungen auf demselben Dateisystem
    liegen wie die eegabrechnung-Installation."""
    if inst.host_access != "local" or not inst.compose.dir:
        return None
    try:
        if os.stat(DATA_DIR).st_dev == os.stat(inst.compose.dir).st_dev:
            return (f"Sicherungen ({DATA_DIR}) liegen auf demselben Dateisystem wie eegabrechnung "
                    f"({inst.compose.dir}) – DATA_PATH auf eine eigene Platte/Partition legen")
    except OSError:
        return None
    return None


def host_health(inst: InstanceConfig) -> dict:
    """Zustand der Container und Speicherplatz auf dem eegabrechnung-Host."""
    ops = HostOps(inst)
    d = ops.docker
    out = ops.x.run(
        f"{d} ps -a --filter label={LABEL_PROJECT}={q(ops.project)} "
        "--format '{{.Names}}|{{.State}}|{{.Status}}'", check=False)
    containers = []
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) == 3:
            containers.append({"name": parts[0], "state": parts[1], "status": parts[2]})
    root = ops.x.run(f"{d} info -f '{{{{.DockerRootDir}}}}'", check=False).strip() or "/var/lib/docker"
    disks = []
    for path in dict.fromkeys([ops.compose_dir, root]):
        line = ops.x.run(f"df -P {q(path)} | tail -1", check=False).split()
        if len(line) >= 6 and line[4].endswith("%"):
            disks.append({"path": path, "mount": line[5], "used_percent": int(line[4][:-1]),
                          "free_gb": round(int(line[3]) / 1048576, 1)})
    return {"containers": containers, "disks": disks, "project": ops.project}
