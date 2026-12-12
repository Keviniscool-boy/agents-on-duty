"""Offline backup and empty-target restore for the standard single-host Compose stack.

No .env contents are read or copied by this module. Compose handles credentials;
database commands read them inside the MySQL container, never from argv.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone


TREES = ("data", "vector_store", "knowledge_base")
FORMAT = 1
DATABASE_PATHS = {"AUTH_DATABASE_PATH": "/app/data/app.db",
                  "AFTER_SALES_DB_PATH": "/app/data/after_sales.sqlite3"}


class RecoveryError(RuntimeError):
    pass


def run(args, *, stdin=None, stdout=subprocess.PIPE):
    # Do not echo stderr: Docker/Compose errors can contain interpolated secrets.
    try:
        result = subprocess.run(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise RecoveryError("External command failed; inspect Docker/Compose locally.") from None
    return result.stdout or b""


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def root_fingerprint(root):
    return hashlib.sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()


def database_layout(env):
    result = {}
    for name, default in DATABASE_PATHS.items():
        path = PurePosixPath(env.get(name) or default)
        result[name] = str(path if path.is_absolute() else PurePosixPath("/app") / path)
    return result


def safe_files(root):
    if root.is_symlink():
        raise RecoveryError("Symlinks are unsupported in backup trees.")
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or (not path.is_file() and not path.is_dir()):
            raise RecoveryError("Only ordinary files and directories are supported.")
        if path.is_file():
            yield path


def sqlite_file(path):
    with path.open("rb") as source:
        return source.read(16) == b"SQLite format 3\x00"


def check_sqlite(path):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RecoveryError("SQLite integrity check failed.")
    except sqlite3.Error:
        raise RecoveryError("SQLite integrity check failed.") from None


def copy_tree(source, target, *, sqlite_snapshot=False):
    target.mkdir(parents=True)
    files = list(safe_files(source))
    databases = {p for p in files if sqlite_snapshot and sqlite_file(p)}
    if sqlite_snapshot and any(p.suffix in {".db", ".sqlite", ".sqlite3"} and p not in databases for p in files):
        raise RecoveryError("Invalid SQLite database in data directory.")
    sidecars = {Path(str(p) + suffix) for p in databases for suffix in ("-wal", "-shm", "-journal")}
    for path in files:
        if path in sidecars:
            continue
        destination = target / path.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path in databases:
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src:
                    with closing(sqlite3.connect(destination)) as dst:
                        src.backup(dst)
                        dst.execute("PRAGMA journal_mode=DELETE")
            except sqlite3.Error:
                raise RecoveryError("SQLite snapshot failed.") from None
            check_sqlite(destination)
        else:
            shutil.copy2(path, destination)


def inventory(root):
    return {str(p.relative_to(root).as_posix()): {"bytes": p.stat().st_size, "sha256": digest(p)}
            for p in safe_files(root) if p.name != "manifest.json" or p.parent != root}


def verify(source):
    source = Path(source).resolve()
    try:
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        if manifest["format"] != FORMAT or manifest["complete"] is not True:
            raise ValueError()
        expected = manifest["files"]
        if not isinstance(expected, dict) or "mysql.sql" not in expected:
            raise ValueError()
        for name in expected:
            parts = PurePosixPath(name).parts
            if ("\\" in name or not parts or PurePosixPath(name).is_absolute()
                    or ".." in parts or ":" in name
                    or (name != "mysql.sql" and parts[0] not in TREES)):
                raise ValueError()
        if inventory(source) != expected or not (source / "mysql.sql").stat().st_size:
            raise ValueError()
        for name in TREES:
            if not (source / name).is_dir():
                raise ValueError()
        for path in safe_files(source / "data"):
            if sqlite_file(path):
                check_sqlite(path)
        if not all(isinstance(manifest.get(k), str) and manifest[k]
                   for k in ("source_root", "project", "commit", "mysql_container", "app_image", "database")):
            raise ValueError()
        if not isinstance(manifest.get("database_layout"), dict) or set(manifest["database_layout"]) != set(DATABASE_PATHS):
            raise ValueError()
        return manifest
    except (OSError, ValueError, KeyError, TypeError):
        raise RecoveryError("Backup is incomplete, corrupt or unsupported.") from None


class Compose:
    def __init__(self, root, project=None):
        self.root = Path(root).resolve()
        self.command = ["docker", "compose", "--project-directory", str(self.root),
                        "-f", str(self.root / "docker-compose.yml")]
        if project:
            self.command += ["--project-name", project]
        self.config = json.loads(run(self.command + ["config", "--format", "json"]))
        self.project = self.config["name"]
        services = self.config["services"]
        app = services["app"]
        for name in ("data", "vector_store"):
            mounts = [v for v in app.get("volumes", []) if v["target"] == "/app/" + name]
            if (len(mounts) != 1 or mounts[0]["type"] != "bind"
                    or Path(mounts[0]["source"]).resolve() != self.root / name):
                raise RecoveryError("Only the standard data/vector_store bind mounts are supported.")
        self.validate_environment(app.get("environment", {}))
        if services["mysql"].get("environment", {}).get("MYSQL_DATABASE") != app.get("environment", {}).get("MYSQL_DATABASE", "smart_cs"):
            raise RecoveryError("App and MySQL must use the same database.")

    @staticmethod
    def validate_environment(env):
        for name in ("AUTH_DATABASE_PATH", "AFTER_SALES_DB_PATH"):
            if env.get(name):
                path = PurePosixPath(env[name])
                path = path if path.is_absolute() else PurePosixPath("/app") / path
                if ".." in path.parts or not path.is_relative_to("/app/data"):
                    raise RecoveryError("Custom SQLite paths outside /app/data are unsupported.")

    def call(self, *args, **kwargs):
        return run(self.command + list(args), **kwargs)

    def container(self, service):
        value = self.call("ps", "--all", "--quiet", service).decode().split()
        if len(value) != 1:
            raise RecoveryError("Expected one container for required service: " + service)
        return json.loads(run(["docker", "inspect", value[0]]))[0]

    def running(self):
        return set(self.call("ps", "--status", "running", "--services").decode().split())

    def mysql(self, command, *, stdin=None, stdout=subprocess.PIPE):
        return self.call("exec", "-T", "mysql", "sh", "-c",
                         'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; ' + command,
                         stdin=stdin, stdout=stdout)

    def commit(self):
        return run(["git", "-C", str(self.root), "rev-parse", "HEAD"]).decode().strip()

    def image(self):
        name = self.config["services"]["app"].get("image") or self.project + "-app"
        return run(["docker", "image", "inspect", name, "--format", "{{.Id}}"]).decode().strip()


def backup(stack, destination):
    destination = Path(destination)
    if destination.is_symlink():
        raise RecoveryError("Backup destination must not be a symlink.")
    destination = destination.resolve()
    if destination.exists() or destination.is_relative_to(stack.root):
        raise RecoveryError("Choose a new backup directory outside the checkout.")
    app = stack.container("app")
    mysql = stack.container("mysql")
    for name in ("data", "vector_store"):
        if not any(m["Type"] == "bind" and m["Destination"] == "/app/" + name
                   and Path(m["Source"]).resolve() == stack.root / name for m in app["Mounts"]):
            raise RecoveryError("Running app mounts do not match this checkout.")
    env = dict(item.split("=", 1) for item in app["Config"]["Env"] if "=" in item)
    stack.validate_environment(env)
    if env.get("MYSQL_HOST") != "mysql" or env.get("MYSQL_DATABASE", "smart_cs") != stack.config["services"]["mysql"]["environment"]["MYSQL_DATABASE"]:
        raise RecoveryError("Running app database does not match the Compose MySQL service.")
    running = stack.running()
    if "mysql" not in running:
        raise RecoveryError("MySQL must be running before backup.")
    restart = sorted(running & {"frontend", "app"})
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".aod-backup-", dir=destination.parent))
    try:
        try:
            if restart:
                stack.call("stop", "--timeout", "30", *restart)
            if stack.running() & {"app", "frontend"}:
                raise RecoveryError("Application did not stop; no backup published.")
            with (stage / "mysql.sql").open("wb") as dump:
                stack.mysql('exec mysqldump -uroot --single-transaction --skip-lock-tables '
                            '--no-tablespaces --set-gtid-purged=OFF --hex-blob --routines --events '
                            '--triggers --default-character-set=utf8mb4 "$MYSQL_DATABASE"', stdout=dump)
            for name in ("data", "vector_store"):
                copy_tree(stack.root / name, stage / name, sqlite_snapshot=name == "data")
            # The corpus must match the deployed image, not a possibly edited host checkout.
            run(["docker", "cp", app["Id"] + ":/app/knowledge_base", str(stage / "knowledge_base")])
            manifest = {"format": FORMAT, "complete": True,
                        "created_at": datetime.now(timezone.utc).isoformat(),
                        "source_root": root_fingerprint(stack.root), "project": stack.project,
                        "commit": stack.commit(), "mysql_container": mysql["Id"],
                        "app_image": app["Image"], "database_layout": database_layout(env),
                        "database": env.get("MYSQL_DATABASE", "smart_cs"), "files": inventory(stage)}
            (stage / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            verify(stage)
            stage.rename(destination)
        finally:
            # start (not up) restores exactly the originally running containers/images.
            if restart:
                stack.call("start", *restart)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    return destination


def restore(stack, source):
    source = Path(source).resolve()
    manifest = verify(source)  # Complete integrity check before touching target storage.
    if stack.project == manifest["project"] or root_fingerprint(stack.root) == manifest["source_root"]:
        raise RecoveryError("Restore requires a different checkout and Compose project.")
    if stack.commit() != manifest["commit"]:
        raise RecoveryError("Checkout commit must match the backup before restore.")
    if stack.image() != manifest["app_image"]:
        raise RecoveryError("Target app image must match the backup image; load/tag that image first.")
    target_env = stack.config["services"]["app"].get("environment", {})
    if (database_layout(target_env) != manifest["database_layout"]
            or target_env.get("MYSQL_DATABASE", "smart_cs") != manifest["database"]):
        raise RecoveryError("Target database names/paths must match the backup.")
    if stack.running() & {"app", "frontend", "redis"}:
        raise RecoveryError("Stop target app/frontend/redis; only target MySQL may run.")
    mysql = stack.container("mysql")
    if mysql["Id"] == manifest["mysql_container"] or "mysql" not in stack.running():
        raise RecoveryError("A separate, running MySQL container is required.")
    # Redis is ephemeral. A pre-existing cache could expose post-backup/stale state.
    redis_ids = stack.call("ps", "--all", "--quiet", "redis").decode().split()
    if redis_ids:
        raise RecoveryError("Restore into a project with no Redis container; create a fresh cache afterward.")
    for name in ("data", "vector_store"):
        path = stack.root / name
        if path.is_symlink() or (path.exists() and (not path.is_dir() or any(path.iterdir()))):
            raise RecoveryError("Target data/vector_store must be empty.")
    # Corpus is tracked code; only replace the matching checkout's exact corpus.
    host_corpus = stack.root / "knowledge_base"
    if host_corpus.is_symlink() or inventory(host_corpus) != inventory(source / "knowledge_base"):
        raise RecoveryError("Target corpus differs from the backed-up deployed corpus.")
    tables = stack.mysql('exec mysql -uroot --batch --skip-column-names "$MYSQL_DATABASE" '
                         '-e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()"')
    if tables.strip() != b"0":
        raise RecoveryError("Target MySQL database must be empty; no data overwritten.")
    # Import only after every preflight succeeds. An interrupted restore is left stopped
    # for inspection; retry requires another empty target (never drop tables automatically).
    for name in ("data", "vector_store"):
        target = stack.root / name
        if target.exists():
            target.rmdir()
        copy_tree(source / name, target)
    with (source / "mysql.sql").open("rb") as dump:
        stack.mysql('exec mysql -uroot --default-character-set=utf8mb4 "$MYSQL_DATABASE"', stdin=dump)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "verify", "restore"))
    parser.add_argument("--project-directory", type=Path, default=Path.cwd())
    parser.add_argument("--project-name")
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "verify":
            if not args.source:
                parser.error("verify requires --source")
            result = verify(args.source)
            print("Backup verified; format", result["format"], "files", len(result["files"]))
        elif args.action == "backup":
            if not args.destination:
                parser.error("backup requires --destination")
            result = backup(Compose(args.project_directory, args.project_name), args.destination)
            print("Backup published:", result)
        else:
            if not args.source or not args.project_name:
                parser.error("restore requires --source and an explicit --project-name")
            restore(Compose(args.project_directory, args.project_name), args.source)
            print("Restore imported; services remain stopped. Validate before opening traffic.")
    except (RecoveryError, OSError) as exc:
        # Never include exception detail: filenames and subprocess errors may carry secrets.
        print(str(exc) if isinstance(exc, RecoveryError) else "Filesystem operation failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
