"""Host-seitige Sicherungen einer eegabrechnung-Installation über Docker:
Datenbank (pg_dump), Docker-Volumes (Rechnungs-PDFs, Dokumente, …) und
Konfigurationsdateien (.env, Compose-Dateien, Caddyfile)."""
from __future__ import annotations

import fnmatch
import json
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
        self._done_projects: set[str] = set()
        self.last_warnings: list[str] = []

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


    # -------------------------------------------------------------- weitere Container
    def list_containers(self) -> list[dict]:
        """Alle anderen Container auf dem Rechner (nicht eegabrechnung, nicht diese Appliance)."""
        try:
            own = self.project
        except Exception:
            own = None
        fmt = ('{{.Names}}|{{.Image}}|{{.State}}|{{.Status}}|{{.Label "%s"}}|{{.Label "%s"}}'
               % (LABEL_PROJECT, LABEL_SERVICE))
        out = self.x.run(f"{self.docker} ps -a --format {q(fmt)}")
        mounts = {}
        mfmt = '{{.Name}}|{{len .Mounts}}'
        for line in self.x.run(f"{self.docker} inspect --format {q(mfmt)} $({self.docker} ps -aq)",
                               check=False).splitlines():
            n, _, cnt = line.strip().lstrip("/").partition("|")
            if cnt.isdigit():
                mounts[n] = int(cnt)
        res = []
        for line in out.splitlines():
            p = line.strip().split("|")
            if len(p) != 6:
                continue
            name, image, st, status, project, service = p
            if own and project == own:
                continue
            if "eegabrechnung-backup" in image or service == "eegabrechnung-backup":
                continue
            res.append({"name": name, "image": image, "state": st, "status": status,
                        "project": project, "service": service, "mounts": mounts.get(name, 0),
                        "database": _db_kind(image)})
        return sorted(res, key=lambda r: (r["project"] or "~", r["name"]))

    def backup_container(self, name: str, dest: Path) -> list[dict]:
        """Sichert einen weiteren Container: docker inspect, Daten-Volumes/-Verzeichnisse,
        Datenbank-Dump (Postgres/MySQL/MariaDB) und die Compose-Konfiguration seines Projekts."""
        self.last_warnings = []
        files: list[dict] = []
        raw = self.x.run(f"{self.docker} inspect {q(name)}")
        info = json.loads(raw)[0]
        dest.mkdir(parents=True, exist_ok=True)
        insp = dest / "inspect.json"
        insp.write_text(json.dumps(info, indent=2))
        files.append({"kind": "inspect", "path": insp})
        image = (info.get("Config") or {}).get("Image", "")
        labels = (info.get("Config") or {}).get("Labels") or {}
        running = (info.get("State") or {}).get("Running", False)
        db = _db_kind(image)
        skip_dest = {"postgres": "/var/lib/postgresql", "mysql": "/var/lib/mysql"}.get(db)
        if db and running:
            try:
                f = dest / ("database.sql.gz")
                inner = {
                    "postgres": 'pg_dumpall -U "${POSTGRES_USER:-postgres}"',
                    "mysql": 'mysqldump --all-databases --single-transaction -uroot '
                             '-p"${MYSQL_ROOT_PASSWORD:-$MARIADB_ROOT_PASSWORD}"',
                }[db]
                self.x.run_to_file(f"{self.docker} exec {q(name)} sh -c {q(inner + ' | gzip')}", f)
                files.append({"kind": "database", "path": f, "engine": db})
            except Exception as ex:
                self.last_warnings.append(f"Datenbank-Dump nicht möglich ({ex}) – Datenverzeichnis wird als Datei kopiert")
                skip_dest = None
        elif db and not running:
            self.last_warnings.append("Datenbank-Container läuft nicht – Datenverzeichnis wird als Datei kopiert")
            skip_dest = None
        for m in info.get("Mounts") or []:
            typ, dst = m.get("Type"), m.get("Destination", "")
            src = m.get("Name") if typ == "volume" else m.get("Source")
            if typ not in ("volume", "bind") or not src or "docker.sock" in src:
                continue
            if typ == "bind" and not m.get("RW", True):
                continue
            if skip_dest and dst.startswith(skip_dest):
                continue
            if any(fnmatch.fnmatch(src, p) for p in self.c.exclude_volumes):
                continue
            f = dest / f"{self.archive_name(src)}.tar.gz"
            self.archive_volume(src, f)
            files.append({"kind": "volume", "path": f, "volume": src, "mount": dst})
        project, wdir = labels.get(LABEL_PROJECT), labels.get(LABEL_DIR)
        if project and wdir and project not in self._done_projects:
            self._done_projects.add(project)
            cfgs = [c.strip() for c in (labels.get("com.docker.compose.project.config_files") or "").split(",") if c.strip()]
            rel = [os.path.relpath(c, wdir) for c in cfgs if c.startswith(wdir.rstrip("/") + "/")]
            pats = " ".join(q(x) for x in rel) + " .env *.env *.toml *.ini *.conf *.yml *.yaml *.json Caddyfile Dockerfile config secrets"
            inner = f"cd /c && L=$(ls -d {pats} 2>/dev/null | sort -u); [ -n \"$L\" ] && tar czf - $L"
            f = dest / "compose-config.tar.gz"
            try:
                self.x.run_to_file(f"{self.docker} run --rm --network none -v {q(wdir)}:/c:ro "
                                   f"--entrypoint sh {q(self.c.helper_image)} -c {q(inner)}", f)
                files.append({"kind": "config", "path": f, "dir": wdir, "project": project})
            except Exception as ex:
                self.last_warnings.append(f"Compose-Konfiguration aus {wdir} nicht gesichert: {ex}")
        return files


    # -------------------------------------------------------------- Wiederherstellung
    def running_project_containers(self, keep_postgres: bool = True) -> list[str]:
        out = self.x.run(f"{self.docker} ps --filter label={LABEL_PROJECT}={q(self.project)} "
                         "--format '{{.Names}}'", check=False)
        names = [n.strip() for n in out.splitlines() if n.strip()]
        if keep_postgres:
            names = [n for n in names if n != self.postgres_container()]
        return names

    def container_state(self, name: str) -> str | None:
        """running/exited/… oder None, wenn es den Container nicht gibt."""
        out = self.x.run(f"{self.docker} inspect --format '{{{{.State.Status}}}}' {q(name)}", check=False).strip()
        return out or None

    def stop(self, names: list[str]) -> None:
        if names:
            self.x.run(f"{self.docker} stop " + " ".join(q(n) for n in names), timeout=600)

    def start(self, names: list[str]) -> None:
        if names:
            self.x.run(f"{self.docker} start " + " ".join(q(n) for n in names), timeout=600)

    def restore_database(self, src: Path, stamp: str) -> dict:
        """Spielt einen pg_dump in die eegabrechnung-Datenbank ein. Eine vorhandene Datenbank
        wird nicht überschrieben, sondern vorher umbenannt (<db>_vor_restore_<zeit>) und bleibt
        im Postgres erhalten. Schlägt das Einspielen fehl, wird sie zurückbenannt."""
        pg = self.postgres_container()
        db = self.x.run(f"{self.docker} exec {q(pg)} printenv POSTGRES_DB", check=False).strip() or "postgres"
        keep = f"{db}_vor_restore_{stamp}"[:63]
        script = (
            'set -e; P="psql -U $POSTGRES_USER -d template1 -v ON_ERROR_STOP=1 -qAt"; '
            'if [ "$($P -c "SELECT 1 FROM pg_database WHERE datname = \'$POSTGRES_DB\'")" = 1 ]; then '
            '$P -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = \'$POSTGRES_DB\' '
            'AND pid <> pg_backend_pid()" >/dev/null; '
            f'$P -c "ALTER DATABASE \\"$POSTGRES_DB\\" RENAME TO \\"{keep}\\""; echo RENAMED; fi; '
            '$P -c "CREATE DATABASE \\"$POSTGRES_DB\\" OWNER \\"$POSTGRES_USER\\""')
        out = self.x.run(f"{self.docker} exec {q(pg)} sh -c {q(script)}")
        renamed = "RENAMED" in out
        inner = 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --role="$POSTGRES_USER" 2>&1; echo "__RC=$?"'
        try:
            res = self.x.run_from_file(f"{self.docker} exec -i {q(pg)} sh -c {q(inner)}", src)
        except Exception:
            res = "__RC=99"
        rc = res.rsplit("__RC=", 1)[-1].strip() if "__RC=" in res else "?"
        msgs = [l for l in res.rsplit("__RC=", 1)[0].splitlines() if l.strip()]
        stats = self.database_stats()
        if not stats:
            # nichts Brauchbares eingespielt -> alten Zustand wiederherstellen
            if renamed:
                back = ('set -e; P="psql -U $POSTGRES_USER -d template1 -v ON_ERROR_STOP=1 -qAt"; '
                        '$P -c "DROP DATABASE IF EXISTS \\"$POSTGRES_DB\\" WITH (FORCE)"; '
                        f'$P -c "ALTER DATABASE \\"{keep}\\" RENAME TO \\"$POSTGRES_DB\\""')
                self.x.run(f"{self.docker} exec {q(pg)} sh -c {q(back)}", check=False)
            raise RemoteError("Einspielen fehlgeschlagen, vorherige Datenbank wieder aktiv: "
                              + " | ".join(msgs[-5:]))
        return {"db": db, "kept_as": keep if renamed else None, "rc": rc, "messages": msgs[-10:], "stats": stats}

    def restore_volume(self, volume: str, src: Path) -> None:
        """Ersetzt den Inhalt eines Volumes / Verzeichnisses durch das Archiv."""
        import tarfile
        with tarfile.open(src, "r:gz") as t:
            names = [m.name for m in t.getmembers()[:5]]
        single = names == ["v"]
        inner = "tar xzf - -O v > /v" if single else "find /v -mindepth 1 -delete && tar xzf - -C /v"
        self.x.run_from_file(f"{self.docker} run --rm -i --network none -v {q(volume)}:/v "
                             f"--entrypoint sh {q(self.c.helper_image)} -c {q(inner)}", src)

    def archive_dir_files(self, directory: str, names: list[str], dest: Path) -> int:
        """Sichert die genannten Dateien eines Verzeichnisses (soweit vorhanden)."""
        lst = " ".join(q(n) for n in names)
        inner = (f"cd /c && L=''; for f in {lst}; do [ -e \"$f\" ] && L=\"$L $f\"; done; "
                 "[ -n \"$L\" ] && tar czf - $L || tar czf - --files-from /dev/null")
        return self.x.run_to_file(f"{self.docker} run --rm --network none -v {q(directory)}:/c:ro "
                                  f"--entrypoint sh {q(self.c.helper_image)} -c {q(inner)}", dest)

    def restore_dir_files(self, directory: str, src: Path) -> None:
        """Entpackt ein Konfigurationsarchiv in ein Verzeichnis (nur die enthaltenen Dateien)."""
        self.x.run_from_file(f"{self.docker} run --rm -i --network none -v {q(directory)}:/c "
                             f"--entrypoint sh {q(self.c.helper_image)} -c 'tar xzf - -C /c'", src)

    def dump_container_db(self, name: str, engine: str, dest: Path) -> int:
        inner = {
            "postgres": 'pg_dumpall -U "${POSTGRES_USER:-postgres}"',
            "mysql": 'mysqldump --all-databases --single-transaction -uroot '
                     '-p"${MYSQL_ROOT_PASSWORD:-$MARIADB_ROOT_PASSWORD}"',
        }[engine]
        return self.x.run_to_file(f"{self.docker} exec {q(name)} sh -c {q(inner + ' | gzip')}", dest)

    def restore_container_db(self, name: str, engine: str, src: Path, stamp: str) -> list[str]:
        """Spielt einen Dump eines weiteren Datenbank-Containers ein. Postgres: vorhandene
        Datenbanken werden vorher umbenannt (<name>_vor_restore_<zeit>)."""
        kept = []
        if engine == "postgres":
            P = 'psql -U "${POSTGRES_USER:-postgres}" -d template1 -qAt'
            out = self.x.run(f"{self.docker} exec {q(name)} sh -c " + q(
                P + " -c \"SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'\""))
            for dbn in [l.strip() for l in out.splitlines() if l.strip() and "|" not in l]:
                keep = f"{dbn}_vor_restore_{stamp}"[:63]
                sql = (f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{dbn}'; "
                       f'ALTER DATABASE "{dbn}" RENAME TO "{keep}";')
                self.x.run(f"{self.docker} exec {q(name)} sh -c " + q(P + " -c " + q(sql)))
                kept.append(f"{dbn} → {keep}")
            inner = 'gunzip | psql -U "${POSTGRES_USER:-postgres}" -d postgres -q 2>&1 | tail -5'
        else:
            inner = 'gunzip | mysql -uroot -p"${MYSQL_ROOT_PASSWORD:-$MARIADB_ROOT_PASSWORD}" 2>&1 | tail -5'
        self.x.run_from_file(f"{self.docker} exec -i {q(name)} sh -c {q(inner)}", src)
        return kept


def _db_kind(image: str) -> str | None:
    i = image.lower().split("@")[0]
    base = i.rsplit("/", 1)[-1].split(":")[0]
    if base in ("postgres", "postgis", "timescaledb") or base.startswith("postgres"):
        return "postgres"
    if base in ("mysql", "mariadb"):
        return "mysql"
    return None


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
    # alle übrigen Container auf dem Rechner (für Übersicht und Zusatz-Container)
    others = []
    fmt = '{{.Names}}|{{.State}}|{{.Label "%s"}}|{{.Image}}' % LABEL_PROJECT
    for line in ops.x.run(f"{d} ps -a --format {q(fmt)}", check=False).splitlines():
        p = line.strip().split("|")
        if len(p) < 2 or not p[0]:
            continue
        name, stt = p[0], p[1]
        proj = p[2] if len(p) > 2 else ""
        if proj == ops.project or any(c["name"] == name for c in containers):
            continue
        others.append({"name": name, "state": stt, "project": proj, "image": p[3] if len(p) > 3 else "",
                       "backup": name in inst.compose.extra_containers})
    extra = {o["name"]: o["state"] for o in others if o["backup"]}
    root = ops.x.run(f"{d} info -f '{{{{.DockerRootDir}}}}'", check=False).strip() or "/var/lib/docker"
    disks = []
    for path in dict.fromkeys([ops.compose_dir, root]):
        line = ops.x.run(f"df -P {q(path)} | tail -1", check=False).split()
        if len(line) >= 6 and line[4].endswith("%"):
            disks.append({"path": path, "mount": line[5], "used_percent": int(line[4][:-1]),
                          "free_gb": round(int(line[3]) / 1048576, 1)})
    return {"containers": containers, "disks": disks, "project": ops.project, "extra": extra, "others": others}
