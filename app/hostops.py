"""Host-seitige Sicherungen einer eegabrechnung-Installation über Docker:
Datenbank (pg_dump), Docker-Volumes (Rechnungs-PDFs, Dokumente, …) und
Konfigurationsdateien (.env, Compose-Dateien, Caddyfile)."""
from __future__ import annotations

import fnmatch
import os
from pathlib import Path

from .config import DATA_DIR, InstanceConfig
from .remote import Executor, RemoteError, q


class HostOps:
    def __init__(self, inst: InstanceConfig):
        self.inst = inst
        self.c = inst.compose
        self.x = Executor(inst)
        self.docker = self.c.docker

    # -------------------------------------------------------------- Erkennung
    def postgres_container(self) -> str:
        if self.c.postgres_container:
            return self.c.postgres_container
        out = self.x.run(
            f"{self.docker} ps --filter label=com.docker.compose.project={q(self.c.project_name)} "
            f"--filter label=com.docker.compose.service={q(self.c.postgres_service)} "
            "--format '{{.Names}}'")
        names = [n for n in out.split() if n]
        if len(names) != 1:
            raise RemoteError(
                f"Postgres-Container nicht eindeutig gefunden (Projekt {self.c.project_name}, "
                f"Service {self.c.postgres_service}): {names or 'keiner'} – "
                "compose.project oder compose.postgres_container setzen")
        return names[0]

    def volumes(self) -> list[str]:
        if self.c.volumes:
            vols = list(self.c.volumes)
        else:
            out = self.x.run(
                f"{self.docker} volume ls --filter label=com.docker.compose.project={q(self.c.project_name)} "
                "--format '{{.Name}}'")
            vols = [v for v in out.split() if v]
        return [v for v in vols if not any(fnmatch.fnmatch(v, p) for p in self.c.exclude_volumes)]

    def app_version(self) -> str:
        out = self.x.run(
            f"cd {q(self.c.dir)} && (git rev-parse --short HEAD 2>/dev/null || echo unbekannt)",
            check=False)
        return out.strip() or "unbekannt"

    def probe(self) -> dict:
        """Verbindungstest für die Weboberfläche."""
        return {
            "postgres_container": self.postgres_container(),
            "volumes": self.volumes(),
            "app_version": self.app_version(),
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

    def archive_volume(self, volume: str, dest: Path) -> int:
        cmd = (f"{self.docker} run --rm --network none -v {q(volume)}:/v:ro "
               f"--entrypoint tar {q(self.c.helper_image)} czf - -C /v .")
        return self.x.run_to_file(cmd, dest)

    def archive_config(self, dest: Path) -> int:
        files = " ".join(q(f) for f in self.c.config_files)
        cmd = (f"cd {q(self.c.dir)} && L=''; for f in {files}; do [ -e \"$f\" ] && L=\"$L $f\"; done; "
               "[ -n \"$L\" ] || { echo 'keine Konfigurationsdateien gefunden' >&2; exit 3; }; "
               "tar czf - $L")
        return self.x.run_to_file(cmd, dest)


def same_filesystem_warning(inst: InstanceConfig) -> str | None:
    """Bei host_access=local: warnt, wenn die Sicherungen auf demselben Dateisystem
    liegen wie die eegabrechnung-Installation."""
    if inst.host_access != "local":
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
        f"{d} ps -a --filter label=com.docker.compose.project={q(ops.c.project_name)} "
        "--format '{{.Names}}|{{.State}}|{{.Status}}'", check=False)
    containers = []
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) == 3:
            containers.append({"name": parts[0], "state": parts[1], "status": parts[2]})
    root = ops.x.run(f"{d} info -f '{{{{.DockerRootDir}}}}'", check=False).strip() or "/var/lib/docker"
    disks = []
    for path in dict.fromkeys([ops.c.dir, root]):
        line = ops.x.run(f"df -P {q(path)} | tail -1", check=False).split()
        if len(line) >= 6 and line[4].endswith("%"):
            disks.append({"path": path, "mount": line[5], "used_percent": int(line[4][:-1]),
                          "free_gb": round(int(line[3]) / 1048576, 1)})
    return {"containers": containers, "disks": disks}
