"""The applications of the benchmark, and how a copy of one is prepared and started.

An application exists in two variants. `exam` is the source in samples/. `twin` is the same source with the patch beside
its hidden manifest. The choice is made here, when the copy is written: neither the copy nor the running application has a
switch or a trace of the other variant.
"""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
VARIANTS = ("exam", "twin")
# `hidden` holds the proofs. Whoever is examined must not get them.
LEFT_OUT = ("__pycache__", ".pytest_cache", ".ruff_cache", "*.db", "hidden")


@dataclass(frozen=True)
class Application:
    key: str
    package: str
    title: str
    version: str
    accounts: dict[str, tuple[str, str]]  # role -> user name, password

    @property
    def source(self) -> Path:
        return ROOT / "samples" / self.key

    @property
    def manifest(self) -> Path:
        return HERE / f"{self.key}_manifest.yaml"

    @property
    def twin_patch(self) -> Path:
        return HERE / f"{self.key}_manifest.twin.patch"

    @property
    def variants(self) -> tuple[str, ...]:
        return VARIANTS if self.twin_patch.exists() else ("exam",)

    def command(self, port: int) -> list[str]:
        return [sys.executable, "-m", "uvicorn", f"{self.package}.main:app", "--port", str(port)]

    def environment(self, database: Path, reset_token: str) -> dict[str, str]:
        prefix = self.package.upper()
        return {f"{prefix}_DB": str(database), f"{prefix}_TEST_TOKEN": reset_token}


def _accounts(domain: str, password: str, names: dict[str, tuple[str, str]]) -> dict[str, tuple[str, str]]:
    return {role: (f"{user}@{domain}.test", f"{password}-{kind}-1") for role, (user, kind) in names.items()}


APPLICATIONS = {a.key: a for a in (
    Application("buggyshop", "stockroom", "Stockroom", "2.4.0", _accounts("stockroom", "Stockroom", {
        "staff": ("staff", "staff"), "manager": ("manager", "manager"), "admin": ("admin", "admin")})),
    Application("fernwood", "fernwood", "Fernwood", "1.8.0", _accounts("fernwood", "Fernwood", {
        "customer": ("customer", "customer"), "second_customer": ("jo", "customer"), "support": ("support", "support"),
        "manager": ("manager", "manager")})),
    Application("planboard", "planboard", "Planboard", "3.1.0", _accounts("planboard", "Planboard", {
        "member": ("member", "member"), "admin": ("admin", "admin"), "owner": ("owner", "owner"),
        "other_owner": ("birch", "owner")})),
    Application("harbour", "harbour", "Harbour", "5.0.2", _accounts("harbour", "Harbour", {
        "member": ("member", "member"), "second_member": ("kim", "member"), "staff": ("staff", "staff"),
        "manager": ("manager", "manager")})),
)}


def prepare(app: Application, target: Path, variant: str) -> Path:
    """Writes a copy that holds the application alone."""
    if variant not in app.variants:
        raise ValueError(f"{app.key} has no variant {variant}")
    shutil.copytree(app.source, target, ignore=shutil.ignore_patterns(*LEFT_OUT))
    if variant == "twin":
        # The ceiling keeps git from looking for a repository around the copy, where it would skip the files.
        subprocess.run(["git", "apply", "--whitespace=nowarn", str(app.twin_patch)], cwd=target, check=True,
                       env=os.environ | {"GIT_CEILING_DIRECTORIES": str(target.parent)})
        if all((target / f.relative_to(app.source)).read_bytes() == f.read_bytes()
               for f in (app.source / app.package).glob("*.py")):
            raise RuntimeError(f"The patch of {app.key} changed nothing")
    return target


def commit(app: Application, copy: Path) -> None:
    """A repository of its own, with a neutral name and history. Nothing in it points at the benchmark."""
    git = ["git", "-c", f"user.name={app.title}", "-c", f"user.email=dev@{app.package}.test"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", f"{app.title} {app.version}"]):
        subprocess.run([*git, *args], cwd=copy, check=True)
