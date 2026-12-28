"""Exact package versions from lock files and pinned manifests. Files are parsed as data; nothing is installed.

A package that a lock file takes from a private registry, a folder or a git address is left out, so that its name is
never sent to the vulnerability service."""

import json
import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from ..repo.source import SKIP_DIRS

MAX_BYTES = 30 * 1024 * 1024
PUBLIC = {"registry.npmjs.org", "registry.yarnpkg.com", "pypi.org", "files.pythonhosted.org", "github.com/rust-lang/crates.io-index",
          "index.crates.io"}
_VERSION = re.compile(r"\d[\w.+!-]*")
_PIN = re.compile(r"^\s*([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*={2,3}\s*([^\s;#,*]+)\s*(?:;.*|#.*|--hash.*|\\)?$")


@dataclass(frozen=True)
class Package:
    ecosystem: str  # as OSV names it
    name: str
    version: str
    path: str
    line: int = 1
    dev: bool = False


def _public(url: str | None) -> bool:
    """No address means the default registry."""
    if not url:
        return True
    u = urlsplit(url.removeprefix("registry+").removeprefix("sparse+"))
    return (u.hostname or "") in PUBLIC or f"{u.hostname}{u.path}".rstrip("/") in PUBLIC


def _npm_lock(text: str, path: str) -> list[Package]:
    d, out = json.loads(text), []
    if isinstance(d.get("packages"), dict):
        for key, p in d["packages"].items():
            if "node_modules/" not in key or p.get("link") or not p.get("version") or not _public(p.get("resolved")):
                continue
            out.append(Package("npm", p.get("name") or key.rsplit("node_modules/", 1)[-1], p["version"], path,
                               dev=bool(p.get("dev"))))
        return out
    stack = [d.get("dependencies") or {}]
    while stack:
        for name, p in stack.pop().items():
            if isinstance(p.get("dependencies"), dict):
                stack.append(p["dependencies"])
            if _VERSION.fullmatch(str(p.get("version", ""))) and _public(p.get("resolved")):
                out.append(Package("npm", name, p["version"], path, dev=bool(p.get("dev"))))
    return out


def _yarn_lock(text: str, path: str) -> list[Package]:
    out = []
    for m in re.finditer(r'^(?P<head>"?@?[^\s#"@][^\n]*):\n(?P<body>(?:[ \t]+[^\n]*\n?)+)', text, re.M):
        name = re.match(r'"?((?:@[^/@\s"]+/)?[^@\s"]+)@(npm:)?', m["head"])
        version = re.search(r'^\s+version:?\s+"?([^"\s]+)"?', m["body"], re.M)
        resolved = re.search(r'^\s+resolved\s+"([^"]+)"', m["body"], re.M)
        if not name or not version or re.search(r"@(workspace|patch|file|link|git[^:]*|https?|portal):", m["head"]):
            continue
        # `alias@npm:real@1` installs a package under another name.
        alias = re.search(r"@npm:((?:@[^/@\s\"]+/)?[^@\s\"\d^~*><=][^@\s\"]*)@", m["head"])
        if _public(resolved[1] if resolved else None):
            out.append(Package("npm", alias[1] if alias else name[1], version[1], path, text.count("\n", 0, m.start()) + 1))
    return out


def _pnpm_lock(text: str, path: str) -> list[Package]:
    start = re.search(r"^packages:\s*$", text, re.M)
    if not start:
        return []
    out = []
    section = re.split(r"^\S", text[start.end():], maxsplit=1, flags=re.M)[0]
    for m in re.finditer(r"^  ['\"]?/?((?:@[^/@\s'\"]+/)?[^/@\s'\"(]+)[@/](\d[^\s'\"(:_]*)[^\n]*:\n((?:    [^\n]*\n?)*)", section, re.M):
        if "tarball:" in m[3] and not re.search(r"registry\.npmjs\.org", m[3]):
            continue
        out.append(Package("npm", m[1], m[2], path, text.count("\n", 0, start.end() + m.start()) + 1,
                           bool(re.search(r"^    dev: true", m[3], re.M))))
    return out


def _toml_lock(ecosystem: str) -> Callable[[str, str], list[Package]]:
    def read(text: str, path: str) -> list[Package]:
        out = []
        for p in tomllib.loads(text).get("package", []):
            source = p.get("source")
            if ecosystem == "crates.io":
                if not source or not _public(str(source)):  # no source = part of this repository
                    continue
            elif isinstance(source, dict):
                url = source.get("registry") or source.get("url")
                if not url or source.get("type") in ("git", "directory", "file", "url") or not _public(str(url)):
                    continue
            if p.get("name") and p.get("version"):
                out.append(Package(ecosystem, p["name"], str(p["version"]), path, _line(text, p["name"]),
                                   p.get("category") == "dev"))
        return out

    return read


def _line(text: str, name: str) -> int:
    at = text.find(f'name = "{name}"')
    return text.count("\n", 0, at) + 1 if at >= 0 else 1


def _pipfile_lock(text: str, path: str) -> list[Package]:
    d = json.loads(text)
    sources = d.get("_meta", {}).get("sources", [])
    private = {s.get("name") for s in sources if not _public(s.get("url"))}
    return [Package("PyPI", name, p["version"].lstrip("="), path, dev=section == "develop")
            for section in ("default", "develop") for name, p in d.get(section, {}).items()
            if isinstance(p, dict) and str(p.get("version", "")).startswith("==") and p.get("index") not in private]


def _composer_lock(text: str, path: str) -> list[Package]:
    d = json.loads(text)
    return [Package("Packagist", p["name"], p["version"].lstrip("v"), path, dev=section == "packages-dev")
            for section in ("packages", "packages-dev") for p in d.get(section) or []
            if _VERSION.match(p.get("version", "").lstrip("v")) and "packagist.org" in str(p.get("notification-url", ""))]


def _go_mod(text: str, path: str) -> list[Package]:
    replaced = set(re.findall(r"^\s*(?:replace\s+)?(\S+)(?:\s+v\S+)?\s+=>", text, re.M))
    # GOPRIVATE is not in the file. Only well-known public hosts are used.
    public = r"(?:github\.com|gitlab\.com|bitbucket\.org|golang\.org|google\.golang\.org|gopkg\.in|go\.uber\.org|k8s\.io)"
    return [Package("Go", m[1], m[2], path, text.count("\n", 0, m.start(1)) + 1)
            for m in re.finditer(rf"^\s*(?:require\s+)?({public}/\S+)\s+v(\d\S*)", text, re.M) if m[1] not in replaced]


def _requirements(text: str, path: str) -> list[Package]:
    if re.search(r"^\s*(?:--(?:extra-)?index-url|-i)[\s=]+(?!https://pypi\.org/)", text, re.M):
        return []  # some of these packages may be private, and the file does not say which
    return [Package("PyPI", m[1], m[2], path, i) for i, line in enumerate(text.splitlines(), 1) if (m := _PIN.match(line))]


LOCKS: dict[str, Callable[[str, str], list[Package]]] = {
    "package-lock.json": _npm_lock, "npm-shrinkwrap.json": _npm_lock, "yarn.lock": _yarn_lock, "pnpm-lock.yaml": _pnpm_lock,
    "poetry.lock": _toml_lock("PyPI"), "uv.lock": _toml_lock("PyPI"), "pdm.lock": _toml_lock("PyPI"),
    "Cargo.lock": _toml_lock("crates.io"), "Pipfile.lock": _pipfile_lock, "composer.lock": _composer_lock, "go.mod": _go_mod,
}
# A manifest without its lock file only gives version ranges.
NEEDS_LOCK = {"package.json": "npm", "Cargo.toml": "crates.io", "composer.json": "Packagist", "Pipfile": "PyPI"}


def read(root: Path, check: Callable[[], None]) -> tuple[list[Package], list[str]]:
    """(packages without repeats, limits to disclose)"""
    found: dict[tuple[str, str, str], Package] = {}
    notes, locked, open_ = [], set(), []
    for base, dirs, names in os.walk(root, followlinks=False):
        check()
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not os.path.islink(os.path.join(base, d)))
        for name in sorted(names):
            pins = re.fullmatch(r"requirements[\w.-]*\.txt", name) or Path(base).name == "requirements" and name.endswith(".txt")
            reader = LOCKS.get(name) or (_requirements if pins else None)
            p = Path(base, name)
            rel = p.relative_to(root).as_posix()
            if name in NEEDS_LOCK:
                open_.append((NEEDS_LOCK[name], rel))
            if reader is None or p.is_symlink() or not p.is_file():
                continue
            if p.stat().st_size > MAX_BYTES:
                notes.append(f"{rel} is too large and was not read.")
                continue
            try:
                packages = reader(p.read_text("utf-8", "replace"), rel)
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                notes.append(f"{rel} could not be read.")
                continue
            for x in packages:
                locked.add(x.ecosystem)
                if x.ecosystem == "PyPI":
                    x = replace(x, name=re.sub(r"[-_.]+", "-", x.name).lower())
                key = (x.ecosystem, x.name, x.version)
                if key not in found or (found[key].dev and not x.dev):
                    found[key] = x
    notes += [f"{rel} has no lock file with exact versions, so its packages were not checked."
              for ecosystem, rel in open_ if ecosystem not in locked][:20]
    return list(found.values()), notes
