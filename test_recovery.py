"""Offline recovery safeguards and SQLite WAL snapshots (no Docker required)."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from ops import recovery as r


def make_bundle(root):
    root.mkdir()
    for name in r.TREES:
        (root / name).mkdir()
    with closing(sqlite3.connect(root / "data/app.db")) as db, db:
        db.execute("CREATE TABLE users (id TEXT)")
        db.execute("INSERT INTO users VALUES ('customer-a')")
    (root / "knowledge_base/policy.md").write_text("7 days", encoding="utf-8")
    (root / "vector_store/faiss_index").write_bytes(b"index")
    (root / "mysql.sql").write_text("CREATE TABLE history(id INT);", encoding="utf-8")
    manifest = {"format": 1, "complete": True, "source_root": "original-root",
                "project": "original", "commit": "test-commit", "mysql_container": "source-mysql",
                "app_image": "source-image", "database": "smart_cs",
                "database_layout": r.database_layout({}), "files": r.inventory(root)}
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


class FakeStack:
    def __init__(self, root):
        self.root = root
        self.project = "isolated"
        self.calls = []
        self.running_services = {"mysql"}
        self.mysql_id = "target-mysql"
        self.tables = b"0\n"
        self.has_redis = False
        self.config = {"services": {"app": {"environment": {}}}}

    def running(self):
        return self.running_services

    def commit(self):
        return "test-commit"

    def image(self):
        return "source-image"

    def container(self, name):
        return {"Id": self.mysql_id}

    def call(self, *args):
        self.calls.append(args)
        return b"redis-id" if self.has_redis else b""

    def mysql(self, command, **kwargs):
        self.calls.append(command)
        if "stdin" in kwargs:
            self.imported = kwargs["stdin"].read()
        return self.tables


@pytest.fixture
def prepared(tmp_path):
    source = tmp_path / "backup"
    make_bundle(source)
    target = tmp_path / "checkout"
    target.mkdir()
    r.copy_tree(source / "knowledge_base", target / "knowledge_base")
    return source, FakeStack(target)


def test_wal_snapshot_includes_committed_pages_without_sidecars(tmp_path):
    src = tmp_path / "source"
    src.mkdir()
    with closing(sqlite3.connect(src / "checkpoint.sqlite3")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE state(value TEXT)")
        db.execute("INSERT INTO state VALUES ('paused-human-review')")
        db.commit()
        assert (src / "checkpoint.sqlite3-wal").exists()
        r.copy_tree(src, tmp_path / "snapshot", sqlite_snapshot=True)
        with closing(sqlite3.connect(tmp_path / "snapshot/checkpoint.sqlite3")) as restored:
            assert restored.execute("SELECT value FROM state").fetchone() == ("paused-human-review",)
    assert [p.name for p in (tmp_path / "snapshot").iterdir()] == ["checkpoint.sqlite3"]


@pytest.mark.parametrize("damage", ["checksum", "missing", "extra", "manifest", "traversal", "incomplete", "invalid-sqlite"])
def test_verify_rejects_invalid_bundle_before_restore(prepared, damage):
    source, stack = prepared
    manifest = json.loads((source / "manifest.json").read_text())
    if damage == "checksum":
        (source / "mysql.sql").write_text("changed")
    elif damage == "missing":
        (source / "vector_store/faiss_index").unlink()
    elif damage == "extra":
        (source / "unexpected").write_text("extra")
    elif damage == "manifest":
        manifest["format"] = 999
    elif damage == "traversal":
        manifest["files"]["../outside"] = {"bytes": 0, "sha256": ""}
    elif damage == "incomplete":
        manifest["complete"] = False
    else:
        # Valid hash is insufficient: database integrity is checked independently.
        with closing(sqlite3.connect(source / "data/app.db")) as db, db:
            db.execute("PRAGMA writable_schema=ON")
            db.execute("UPDATE sqlite_master SET rootpage=999 WHERE name='users'")
        manifest["files"] = r.inventory(source)
    (source / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(r.RecoveryError):
        r.restore(stack, source)
    assert not stack.calls
    assert not (stack.root / "data").exists()


@pytest.mark.parametrize("reason", ["same-project", "same-root", "version", "image", "layout", "running", "same-mysql", "data", "index", "corpus", "mysql", "redis"])
def test_restore_refuses_unsafe_target_without_import(prepared, reason):
    source, stack = prepared
    if reason == "same-project":
        stack.project = "original"
    elif reason == "same-root":
        manifest = json.loads((source / "manifest.json").read_text())
        manifest["source_root"] = r.root_fingerprint(stack.root)
        (source / "manifest.json").write_text(json.dumps(manifest))
    elif reason == "version":
        stack.commit = lambda: "different"
    elif reason == "image":
        stack.image = lambda: "different-image"
    elif reason == "layout":
        stack.config["services"]["app"]["environment"]["AUTH_DATABASE_PATH"] = "/app/data/different.db"
    elif reason == "running":
        stack.running_services.add("app")
    elif reason == "same-mysql":
        stack.mysql_id = "source-mysql"
    elif reason in {"data", "index"}:
        folder = stack.root / ("data" if reason == "data" else "vector_store")
        folder.mkdir()
        (folder / "existing").write_text("preserve")
    elif reason == "corpus":
        (stack.root / "knowledge_base/policy.md").write_text("different")
    elif reason == "redis":
        stack.has_redis = True
    else:
        stack.tables = b"1\n"
    with pytest.raises(r.RecoveryError):
        r.restore(stack, source)
    assert not hasattr(stack, "imported")


def test_restore_valid_empty_target(prepared):
    source, stack = prepared
    r.restore(stack, source)
    assert stack.imported == (source / "mysql.sql").read_bytes()
    assert (stack.root / "vector_store/faiss_index").read_bytes() == b"index"
    with closing(sqlite3.connect(stack.root / "data/app.db")) as db:
        assert db.execute("SELECT id FROM users").fetchone() == ("customer-a",)
    assert not any(isinstance(call, tuple) and call[0] in {"up", "start"} for call in stack.calls)


def test_copy_refuses_corrupt_sqlite_header(tmp_path):
    (tmp_path / "source").mkdir()
    (tmp_path / "source/app.db").write_text("not SQLite")
    with pytest.raises(r.RecoveryError, match="Invalid SQLite"):
        r.copy_tree(tmp_path / "source", tmp_path / "target", sqlite_snapshot=True)


@pytest.mark.parametrize("path", ["/outside/auth.db", "../auth.db", "data/../auth.db", "C:\\auth.db"])
def test_reject_custom_database_outside_mount(path):
    with pytest.raises(r.RecoveryError):
        r.Compose.validate_environment({"AUTH_DATABASE_PATH": path})


def test_backup_failure_restarts_original_services_and_publishes_nothing(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    stack = FakeStack(root)
    stack.config = {"services": {"mysql": {"environment": {"MYSQL_DATABASE": "smart_cs"}}}}
    stack.validate_environment = r.Compose.validate_environment
    app = {"Id": "source-app", "Image": "image", "Config": {"Env": ["MYSQL_HOST=mysql"]},
           "Mounts": [{"Type": "bind", "Destination": "/app/" + n, "Source": str(root / n)}
                      for n in ("data", "vector_store")]}
    stack.container = lambda name: app if name == "app" else {"Id": "source-mysql"}
    calls = []
    def running():
        return {"app", "mysql", "frontend"} if not calls else {"mysql"}
    def call(*args, **kwargs):
        calls.append(args)
    stack.running = running
    stack.call = call
    def fail(*args, **kwargs):
        raise r.RecoveryError("dump failed")
    stack.mysql = fail
    with pytest.raises(r.RecoveryError, match="dump failed"):
        r.backup(stack, tmp_path / "backup")
    assert calls == [("stop", "--timeout", "30", "app", "frontend"), ("start", "app", "frontend")]
    assert not (tmp_path / "backup").exists()
    assert not list(tmp_path.glob(".aod-backup-*"))


def test_subprocess_error_does_not_echo_credentials(monkeypatch):
    def fail(*args, **kwargs):
        raise r.subprocess.CalledProcessError(1, ["secret"], stderr=b"private-key-value")
    monkeypatch.setattr(r.subprocess, "run", fail)
    with pytest.raises(r.RecoveryError) as captured:
        r.run(["docker"])
    assert "secret" not in str(captured.value)
    assert "private" not in str(captured.value)
