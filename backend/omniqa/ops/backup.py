"""Backup and restore of PostgreSQL and the stored objects. See docs/runbooks/backup.md.

    python -m omniqa.ops.backup create  --target /backups
    python -m omniqa.ops.backup verify  --target /backups --name 20260102T030405Z
    python -m omniqa.ops.backup restore --target /backups --name 20260102T030405Z
    python -m omniqa.ops.backup prune   --target /backups --keep 14

Layout of a target (a folder or s3://bucket/prefix):
    objects/<first two>/<sha256>    content, stored once for all backups
    backups/<name>/database.dump    pg_dump, custom format
    backups/<name>/objects.jsonl.gz the storage key, hash and type of every object
    backups/<name>/manifest.json    checksums, row counts and key fingerprints; written last, so its presence means complete
    backups/<name>/manifest.sha256

The database and the list of objects come from one snapshot. Objects are write-once, so copying them afterwards gives the
same content. The master key is not in a backup: only a fingerprint that tells whether the right key is configured.
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import psycopg
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from psycopg import sql
from sqlalchemy.engine import make_url

from ..core.config import get_settings
from ..core.errors import NotFound
from ..core.storage import get_storage

FORMAT = 1
MANIFEST, CHECKSUM, DUMP, OBJECTS = "manifest.json", "manifest.sha256", "database.dump", "objects.jsonl.gz"


class BackupError(Exception):
    pass


# ---------------------------------------------------------------- where backups are
class Target(Protocol):
    def put(self, name: str, source: Path) -> None: ...
    def fetch(self, name: str, destination: Path) -> None: ...
    def exists(self, name: str) -> bool: ...
    def names(self, prefix: str) -> Iterator[str]: ...
    def delete(self, name: str) -> None: ...


class Folder:
    def __init__(self, root: str):
        self.root = Path(root)
        if not self.root.is_dir():
            raise BackupError(f"{root} is not a folder. Create or mount it first.")

    def put(self, name: str, source: Path) -> None:
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        part = p.with_name(f".{p.name}.{os.getpid()}.part")
        shutil.copyfile(source, part)
        with part.open("rb") as f:
            os.fsync(f.fileno())
        part.replace(p)  # a crash leaves no half-written file under the real name

    def fetch(self, name: str, destination: Path) -> None:
        try:
            shutil.copyfile(self.root / name, destination)
        except FileNotFoundError:
            raise BackupError(f"{name} is missing in the backup") from None

    def exists(self, name: str) -> bool:
        return (self.root / name).is_file()

    def names(self, prefix: str) -> Iterator[str]:
        for p in (self.root / prefix).rglob("*"):
            if p.is_file() and not p.name.endswith(".part"):
                yield p.relative_to(self.root).as_posix()

    def delete(self, name: str) -> None:
        p = self.root / name
        p.unlink(missing_ok=True)
        if p.parent != self.root and p.parent.is_dir() and not any(p.parent.iterdir()):
            p.parent.rmdir()


class Bucket:
    def __init__(self, url: str):
        import boto3

        self.bucket, _, prefix = url.removeprefix("s3://").partition("/")
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        # Backups can be at another provider than the objects, so the endpoint is separate.
        self.c = boto3.client("s3", endpoint_url=os.environ.get("OMNIQA_BACKUP_S3_ENDPOINT") or None)

    def put(self, name: str, source: Path) -> None:
        self.c.upload_file(str(source), self.bucket, self.prefix + name)

    def fetch(self, name: str, destination: Path) -> None:
        if not self.exists(name):
            raise BackupError(f"{name} is missing in the backup")
        self.c.download_file(self.bucket, self.prefix + name, str(destination))

    def exists(self, name: str) -> bool:
        try:
            self.c.head_object(Bucket=self.bucket, Key=self.prefix + name)
            return True
        except self.c.exceptions.ClientError as e:
            if e.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return False
            raise

    def names(self, prefix: str) -> Iterator[str]:
        for page in self.c.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix + prefix):
            for o in page.get("Contents", []):
                yield o["Key"].removeprefix(self.prefix)

    def delete(self, name: str) -> None:
        self.c.delete_object(Bucket=self.bucket, Key=self.prefix + name)


def open_target(where: str) -> Target:
    return Bucket(where) if where.startswith("s3://") else Folder(where)


# ---------------------------------------------------------------- helpers
def say(event: str, **data: Any) -> None:
    print(json.dumps({"event": event, "at": datetime.now(UTC).isoformat(timespec="seconds"), **data}), flush=True)


def sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pool(digest: str) -> str:
    if len(digest) != 64 or not set(digest) <= set("0123456789abcdef"):
        raise BackupError("The backup lists an invalid checksum")
    return f"objects/{digest[:2]}/{digest}"


def key_fingerprints() -> dict[str, str]:
    """Derived one way: it recognises a master key and says nothing about it."""
    s = get_settings()
    keys = {s.master_key_version: s.master_key.get_secret_value(), **s.previous_keys()}
    if not all(keys.values()):
        raise BackupError("OMNIQA_MASTER_KEY is not set")
    return {str(v): HKDF(hashes.SHA256(), 16, None, b"omniqa/backup/fingerprint").derive(k.encode()).hex() for v, k in keys.items()}


def _database() -> tuple[str, dict[str, str]]:
    """The connection for psycopg, and the same as environment variables: a password in arguments is visible to others."""
    raw = get_settings().database_url_owner
    if not raw:
        raise BackupError("OMNIQA_DATABASE_URL_OWNER is not set")
    u = make_url(raw)
    env = {"PGHOST": u.host, "PGPORT": str(u.port or 5432), "PGUSER": u.username, "PGPASSWORD": u.password, "PGDATABASE": u.database,
           "PGSSLMODE": u.query.get("sslmode"), "PGSSLROOTCERT": u.query.get("sslrootcert")}
    return u.set(drivername="postgresql").render_as_string(hide_password=False), {k: v for k, v in env.items() if v}


def _run(args: list[str], env: dict[str, str]) -> None:
    try:
        r = subprocess.run(args, env=os.environ | env, capture_output=True, text=True)  # noqa: S603 - fixed programs, no shell
    except FileNotFoundError:
        raise BackupError(f"{args[0]} is not installed. Use the client tools of the server's major version.") from None
    if r.returncode:
        raise BackupError(f"{args[0]} failed: {r.stderr.strip()[-2000:]}")


def _same_version(program: str, c: psycopg.Connection) -> None:
    """A dump made by newer tools holds settings that the server refuses, which would show only when restoring."""
    try:
        text = subprocess.run([program, "--version"], capture_output=True, text=True).stdout  # noqa: S603 - fixed programs
    except FileNotFoundError:
        raise BackupError(f"{program} is not installed. Use the client tools of the server's major version.") from None
    found, server = re.search(r"\) (\d+)", text), c.info.server_version // 10000
    if not found or int(found[1]) != server:
        raise BackupError(f"{program} has version {found[1] if found else '?'}, but the server has {server}. Use the client tools "
                          "of the server's major version.")


def _contents(c: psycopg.Connection) -> dict[str, Any]:
    """What a restore must bring back: rows per table, and which tables PostgreSQL protects per organisation."""
    tables = [r[0] for r in c.execute("select tablename from pg_tables where schemaname = 'public' order by 1")]
    counts = {t: c.execute(sql.SQL("select count(*) from {}").format(sql.Identifier(t))).fetchone()[0] for t in tables}
    protected = [r[0] for r in c.execute(
        "select relname from pg_class where relnamespace = 'public'::regnamespace and relrowsecurity and relforcerowsecurity "
        "order by 1")]
    policies = c.execute("select count(*) from pg_policies where schemaname = 'public'").fetchone()[0]
    return {"rows": counts, "row_level_security": protected, "policies": policies}


# ---------------------------------------------------------------- commands
def create(target: Target) -> str:
    name = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    base, keys, (dsn, env) = f"backups/{name}", key_fingerprints(), _database()
    if target.exists(f"{base}/{MANIFEST}"):
        raise BackupError(f"{name} exists already")
    with tempfile.TemporaryDirectory(prefix="omniqa-backup-") as tmp:
        work = Path(tmp)
        (work / "started").write_text(name)
        target.put(f"{base}/started", work / "started")  # keeps prune away from the objects of an unfinished backup
        with psycopg.connect(dsn) as c:
            _same_version("pg_dump", c)
            c.isolation_level, c.read_only = psycopg.IsolationLevel.REPEATABLE_READ, True
            snapshot = c.execute("select pg_export_snapshot()").fetchone()[0]
            _run(["pg_dump", "--format=custom", f"--snapshot={snapshot}", f"--file={work / DUMP}"], env)
            contents = _contents(c)
            version = c.execute("show server_version").fetchone()[0]
            schema = c.execute("select version_num from alembic_version").fetchone()[0]
            size = 0
            with gzip.open(work / OBJECTS, "wt", encoding="utf-8") as f, c.cursor("objects") as rows:
                for id_, key, digest, mime in rows.execute("select id, storage_key, sha256, mime_type from evidence_assets order by id"):
                    f.write(json.dumps({"id": id_, "key": key, "sha256": digest, "mime_type": mime}) + "\n")
        say("database_dumped", name=name, bytes=(work / DUMP).stat().st_size)

        copied = total = 0
        problems, expired = [], []
        storage, part = get_storage(), work / "object"
        for o in _listed(work / OBJECTS):
            total += 1
            if target.exists(pool(o["sha256"])):
                continue
            try:
                data = storage.get(o["key"])
            except NotFound:
                if _still_there(dsn, o["id"]):
                    problems.append(f"{o['id']}: the object is missing")
                else:
                    expired.append(o["id"])  # retention removed it after the snapshot
                continue
            if hashlib.sha256(data).hexdigest() != o["sha256"]:
                problems.append(f"{o['id']}: the object does not match its checksum")
                continue
            part.write_bytes(data)
            target.put(pool(o["sha256"]), part)
            copied, size = copied + 1, size + len(data)
        for file in (DUMP, OBJECTS):
            target.put(f"{base}/{file}", work / file)
        manifest = {"format": FORMAT, "name": name, "created_at": datetime.now(UTC).isoformat(), "postgresql": version,
                    "schema": schema, "master_keys": keys, "files": {f: sha256(work / f) for f in (DUMP, OBJECTS)},
                    "objects": total, "problems": problems, "expired": expired, **contents}
        (work / MANIFEST).write_text(json.dumps(manifest, indent=1))
        (work / CHECKSUM).write_text(sha256(work / MANIFEST) + "\n")
        for file in (CHECKSUM, MANIFEST):
            target.put(f"{base}/{file}", work / file)
        target.delete(f"{base}/started")
    say("backup_created", name=name, objects=total, objects_copied=copied, bytes_copied=size, problems=len(problems))
    if problems:
        raise BackupError(f"Backup {name} is stored, but {len(problems)} objects were already damaged or missing: "
                          + "; ".join(problems[:5]))
    return name


def _listed(path: Path) -> Iterator[dict[str, str]]:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for row in f:
            yield json.loads(row)


def _still_there(dsn: str, evidence_id: str) -> bool:
    with psycopg.connect(dsn) as c:
        return c.execute("select 1 from evidence_assets where id = %s", [evidence_id]).fetchone() is not None


def _load(target: Target, name: str, work: Path) -> dict[str, Any]:
    """Fetch the files of a backup and check them against the manifest."""
    if "/" in name or name.startswith("."):
        raise BackupError("That is not the name of a backup")
    for file in (MANIFEST, CHECKSUM, DUMP, OBJECTS):
        target.fetch(f"backups/{name}/{file}", work / file)
    if sha256(work / MANIFEST) != (work / CHECKSUM).read_text().strip():
        raise BackupError("The manifest was changed or damaged")
    manifest = json.loads((work / MANIFEST).read_text())
    if manifest["format"] != FORMAT:
        raise BackupError(f"Backup format {manifest['format']} needs another version of OmniQA")
    for file, digest in manifest["files"].items():
        if sha256(work / file) != digest:
            raise BackupError(f"{file} was changed or damaged")
    return manifest


def verify(target: Target, name: str) -> None:
    """Reads everything once. It cannot replace a trial restore."""
    with tempfile.TemporaryDirectory(prefix="omniqa-backup-") as tmp:
        work = Path(tmp)
        manifest = _load(target, name, work)
        _run(["pg_restore", "--list", str(work / DUMP)], {})
        bad, seen = _known_gaps(manifest), set()
        errors = []
        for o in _listed(work / OBJECTS):
            if o["sha256"] in seen or o["id"] in bad:
                continue
            seen.add(o["sha256"])
            try:
                target.fetch(pool(o["sha256"]), work / "object")
            except BackupError:
                errors.append(f"{o['id']}: the object is not in the backup")
                continue
            if sha256(work / "object") != o["sha256"]:
                errors.append(f"{o['id']}: the object is damaged")
    if errors:
        raise BackupError(f"{len(errors)} objects are bad: " + "; ".join(errors[:5]))
    say("backup_verified", name=name, objects=len(seen), rows=sum(manifest["rows"].values()))


def _known_gaps(manifest: dict[str, Any]) -> set[str]:
    return {p.split(":")[0] for p in manifest["problems"]} | set(manifest["expired"])


def _check_keys(manifest: dict[str, Any]) -> None:
    ours = key_fingerprints()
    wrong = [v for v, f in manifest["master_keys"].items() if ours.get(v) != f]
    if wrong:
        raise BackupError(
            f"The configured master key is not the one of this backup (version {', '.join(wrong)}). Stored credentials would be "
            "unreadable. Set OMNIQA_MASTER_KEY, OMNIQA_MASTER_KEY_VERSION and OMNIQA_MASTER_KEYS_PREVIOUS as they were. "
            "If the key is lost, use --key-lost and enter all credentials again.")


def restore(target: Target, name: str, *, key_lost: bool = False) -> None:
    """Into an empty database. Existing data is never overwritten."""
    dsn, env = _database()
    with tempfile.TemporaryDirectory(prefix="omniqa-restore-") as tmp:
        work = Path(tmp)
        manifest = _load(target, name, work)
        if not key_lost:
            _check_keys(manifest)
        with psycopg.connect(dsn) as c:
            _same_version("pg_restore", c)
            if c.execute("select 1 from pg_tables where schemaname = 'public' limit 1").fetchone():
                raise BackupError("The database is not empty. Restore into a new one.")
            roles = {r[0] for r in c.execute("select rolname from pg_roles where rolname in ('omniqa_app', 'omniqa_system')")}
        if len(roles) < 2:
            raise BackupError("The roles omniqa_app and omniqa_system do not exist. Run scripts/db_roles.sql first.")

        # Objects first: if this stops, the database is still empty and the command can simply run again.
        storage, bad, stored = get_storage(), _known_gaps(manifest), 0
        gone = []
        for o in _listed(work / OBJECTS):
            if o["id"] in bad:
                continue
            try:
                target.fetch(pool(o["sha256"]), work / "object")
            except BackupError:
                gone.append(o["id"])
                continue
            data = (work / "object").read_bytes()
            if hashlib.sha256(data).hexdigest() != o["sha256"]:
                raise BackupError(f"The object of {o['id']} is damaged. Nothing was written to the database.")
            storage.put(o["key"], data, o["mime_type"])
            stored += 1
        _run(["pg_restore", "--single-transaction", "--exit-on-error", "--no-owner", f"--dbname={env['PGDATABASE']}", str(work / DUMP)], env)
        with psycopg.connect(dsn) as c:
            found = _contents(c)
        different = [k for k in ("rows", "row_level_security", "policies") if found[k] != manifest[k]]
        if different:
            raise BackupError(f"The restored database differs from the backup in: {', '.join(different)}. Do not use it.")
    say("backup_restored", name=name, rows=sum(found["rows"].values()), objects=stored, objects_missing=len(gone))
    if gone:
        raise BackupError(f"The database is restored, but {len(gone)} objects are not in the backup: {', '.join(gone[:5])}")


def names(target: Target) -> list[str]:
    """Complete backups, oldest first."""
    return sorted(n.split("/")[1] for n in target.names("backups/") if n.endswith("/" + MANIFEST))


def prune(target: Target, keep: int) -> None:
    files = list(target.names("backups/"))
    recent = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y%m%dT%H%M%SZ")
    if any(n.endswith("/started") and n.split("/")[1] > recent for n in files):
        raise BackupError("A backup is running. Try again later.")
    complete = names(target)
    kept = set(complete[-keep:])
    if not kept:
        raise BackupError("There is no complete backup, so nothing is deleted.")
    needed = set()
    with tempfile.TemporaryDirectory(prefix="omniqa-prune-") as tmp:
        for name in kept:  # a damaged backup stops here, before anything is deleted
            _load(target, name, Path(tmp))
            needed |= {pool(o["sha256"]) for o in _listed(Path(tmp) / OBJECTS)}
    old = sorted((n for n in files if n.split("/")[1] not in kept), key=lambda n: not n.endswith(MANIFEST))
    for n in old:  # the manifest first: without it the rest is not a backup
        target.delete(n)
    unused = [n for n in target.names("objects/") if n not in needed]
    for n in unused:
        target.delete(n)
    say("backups_pruned", kept=sorted(kept), removed=len({n.split("/")[1] for n in old}), objects_removed=len(unused))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m omniqa.ops.backup", description="Back up and restore PostgreSQL and stored objects")
    p.add_argument("command", choices=["create", "verify", "restore", "prune", "list"])
    p.add_argument("--target", required=True, help="Folder or s3://bucket/prefix. Encrypt it: a backup holds customer data")
    p.add_argument("--name", default="latest", help="Backup to verify or restore. Default: the newest")
    p.add_argument("--keep", type=int, default=14, help="For prune: how many backups stay")
    p.add_argument("--key-lost", action="store_true", help="For restore: go on although stored credentials will be unreadable")
    a = p.parse_args(argv)
    try:
        target = open_target(a.target)
        if a.command in ("verify", "restore") and a.name == "latest":
            found = names(target)
            if not found:
                raise BackupError("There is no complete backup in the target")
            a.name = found[-1]
        if a.command == "create":
            create(target)
        elif a.command == "verify":
            verify(target, a.name)
        elif a.command == "restore":
            restore(target, a.name, key_lost=a.key_lost)
        elif a.command == "prune":
            if a.keep < 1:
                raise BackupError("--keep must be at least 1")
            prune(target, a.keep)
        else:
            print("\n".join(names(target)))
    except (BackupError, psycopg.Error, OSError) as e:
        say("backup_failed", command=a.command, error=str(e).strip())
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
