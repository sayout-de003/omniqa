"""The parts of the backup that need no database."""

import gzip
import json

import pytest
from omniqa.core.config import get_settings
from omniqa.ops import backup as b


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("OMNIQA_MASTER_KEY", "k" * 40)
    monkeypatch.setenv("OMNIQA_STORAGE_PATH", str(tmp_path / "live"))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def store(target, tmp_path, name, contents):
    """A complete backup whose dump is not a real one."""
    (tmp_path / b.DUMP).write_text("dump")
    part = tmp_path / "part"
    with gzip.open(tmp_path / b.OBJECTS, "wt") as f:
        for i, c in enumerate(contents):
            part.write_text(c)
            digest = b.sha256(part)
            target.put(b.pool(digest), part)
            f.write(json.dumps({"id": f"ev_{i}", "key": f"org/{i}", "sha256": digest, "mime_type": "text/plain"}) + "\n")
    manifest = {"format": 1, "files": {f: b.sha256(tmp_path / f) for f in (b.DUMP, b.OBJECTS)}, "problems": [], "expired": [],
                "rows": {}, "master_keys": b.key_fingerprints()}
    (tmp_path / b.MANIFEST).write_text(json.dumps(manifest))
    (tmp_path / b.CHECKSUM).write_text(b.sha256(tmp_path / b.MANIFEST))
    for f in (b.DUMP, b.OBJECTS, b.CHECKSUM, b.MANIFEST):
        target.put(f"backups/{name}/{f}", tmp_path / f)


@pytest.fixture
def target(tmp_path):
    (tmp_path / "backups").mkdir()
    return b.Folder(str(tmp_path / "backups"))


def test_prune_keeps_objects_that_a_kept_backup_needs(target, tmp_path):
    store(target, tmp_path, "20250101T000000Z", ["shared", "old"])
    store(target, tmp_path, "20250102T000000Z", ["shared", "new"])
    b.prune(target, 1)
    assert b.names(target) == ["20250102T000000Z"]
    assert len(list(target.names("objects/"))) == 2
    assert not list(target.names("backups/20250101T000000Z/"))


def test_prune_stops_for_a_running_backup_and_a_damaged_one(target, tmp_path):
    store(target, tmp_path, "20250101T000000Z", ["a"])
    store(target, tmp_path, "20250102T000000Z", ["b"])
    (tmp_path / "x").write_text("x")
    target.put("backups/29990101T000000Z/started", tmp_path / "x")
    with pytest.raises(b.BackupError, match="running"):
        b.prune(target, 1)
    target.delete("backups/29990101T000000Z/started")
    target.put(f"backups/20250102T000000Z/{b.OBJECTS}", tmp_path / "x")
    with pytest.raises(b.BackupError, match="damaged"):
        b.prune(target, 1)
    assert len(b.names(target)) == 2


def test_verify_finds_changes(target, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(b, "_run", lambda args, env: None)  # pg_restore --list; the dump here is not a real one
    store(target, tmp_path, "20250101T000000Z", ["a", "b"])
    where = ["--target", str(target.root)]
    assert b.main(["verify", *where]) == 0
    one = next(p for p in (target.root / "objects").rglob("*") if p.is_file())
    one.write_text("changed")
    assert b.main(["verify", *where]) == 1
    assert "damaged" in capsys.readouterr().out
    manifest = target.root / "backups/20250101T000000Z" / b.MANIFEST
    manifest.write_text(manifest.read_text().replace('"rows": {}', '"rows": {"a": 1}'))
    with pytest.raises(b.BackupError, match="manifest"):
        b.verify(target, "20250101T000000Z")


def test_a_wrong_master_key_is_recognised(monkeypatch):
    manifest = {"master_keys": b.key_fingerprints()}
    b._check_keys(manifest)
    assert "k" * 8 not in json.dumps(manifest)
    monkeypatch.setenv("OMNIQA_MASTER_KEY", "z" * 40)
    get_settings.cache_clear()
    with pytest.raises(b.BackupError, match="unreadable"):
        b._check_keys(manifest)


def test_names_cannot_leave_the_target(target):
    for name in ("../x", ".hidden"):
        with pytest.raises(b.BackupError, match="not the name"):
            b.verify(target, name)
    with pytest.raises(b.BackupError, match="checksum"):
        b.pool("../../etc/passwd")
