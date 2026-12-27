"""How to install and test a project. Reads manifests; runs nothing."""

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

PYTHON_IMAGE = "python:3.12-slim"
NODE_IMAGE = "node:22-slim"
JUNIT = "/work/report.xml"
JEST = "/work/report.json"
_LOCAL_REQUIREMENT = re.compile(r"^\s*(-e|--editable|\.{0,2}/|\.\s*$|\.\[|file:|git\+|--(extra-)?index-url|-i\b|--find-links|-f\b|--trusted-host)")


class NoTestSuite(Exception):
    pass


@dataclass
class Plan:
    image: str
    # Files the install stage sees, under /deps/in. Project source is never mounted there.
    install_files: dict[str, str]
    install: list[list[str]]
    test: list[str]
    report: str | None
    env: dict[str, str] = field(default_factory=dict)
    registries: tuple[str, ...] = ()
    notes: list[str] = field(default_factory=list)


def _read(p: Path, limit: int = 5_000_000) -> str:
    return p.read_text("utf-8", "replace") if p.is_file() and not p.is_symlink() and p.stat().st_size <= limit else ""


def _poetry(version) -> str:
    v = version if isinstance(version, str) else (version or {}).get("version", "*") if isinstance(version, dict) else "*"
    if v.strip() in ("", "*"):
        return ""
    if m := re.match(r"^\^(\d+)(.*)$", v):
        # ^0.x allows only patch updates in Poetry
        minor = re.match(r"^\.(\d+)", m[2])
        upper = f"0.{int(minor[1]) + 1}" if m[1] == "0" and minor else str(int(m[1]) + 1)
        return f">={m[1]}{m[2]},<{upper}"
    if v.startswith("~") and not v.startswith("~="):
        return ">=" + v[1:]
    return v if re.match(r"^[<>=!~]", v) else f"=={v}"


def _python_requirements(root: Path, notes: list[str]) -> dict[str, str]:
    files: dict[str, str] = {}
    candidates = sorted(root.glob("requirements*.txt")) + sorted(root.glob("requirements/*.txt"))
    for p in candidates:
        kept = []
        for line in _read(p).splitlines():
            if _LOCAL_REQUIREMENT.match(line) or " @ " in line.split("#")[0]:
                notes.append(f"{p.name}: skipped `{line.strip()[:80]}`; only packages from PyPI are installed.")
            else:
                kept.append(line)
        files[p.relative_to(root).as_posix()] = "\n".join(kept) + "\n"
    generated: list[str] = []
    try:
        d = tomllib.loads(_read(root / "pyproject.toml"))
    except tomllib.TOMLDecodeError:
        d = {}
        notes.append("pyproject.toml is not valid.")
    project = d.get("project", {})
    groups = [project.get("dependencies", [])]
    for source in (project.get("optional-dependencies", {}), d.get("dependency-groups", {})):
        groups += [v for k, v in source.items() if re.search(r"(?i)test|dev|ci", k)]
    for g in groups:
        generated += [r for r in g if isinstance(r, str) and " @ " not in r]
    poetry = d.get("tool", {}).get("poetry", {})
    tables = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {}),
              *(g.get("dependencies", {}) for g in poetry.get("group", {}).values())]
    for t in tables:
        generated += [f"{k}{_poetry(v)}" for k, v in t.items()
                      if k != "python" and not (isinstance(v, dict) and ("path" in v or "git" in v))]
    if generated:
        files["omniqa-generated.txt"] = "\n".join(generated) + "\n"
    return files


def _python(root: Path, command: list[str] | None) -> Plan:
    notes: list[str] = []
    files = _python_requirements(root, notes)
    top = [f for f in files if "/" not in f] or list(files)
    pip = ["/deps/venv/bin/python", "-m", "pip", "install", "--no-input", "--disable-pip-version-check", "--no-cache-dir"]
    refs = [x for f in top for x in ("-r", f)]
    install = [["python", "-m", "venv", "/deps/venv"], [*pip, "pytest", *refs]]
    test = command or ["python", "-m", "pytest", "-q"]
    report = None
    if any(re.search(r"(^|/)(pytest|py\.test)$", a) for a in test):
        test = [*test, "-p", "no:cacheprovider", f"--junitxml={JUNIT}"]
        report = "junit"
    return Plan(PYTHON_IMAGE, files, install, test, report,
                {"PATH": "/deps/venv/bin:/usr/local/bin:/usr/bin:/bin", "PYTHONPATH": "/work/src:/work/src/src",
                 "PYTHONDONTWRITEBYTECODE": "1"},
                ("pypi.org", "files.pythonhosted.org"), notes)


def _node(root: Path, command: list[str] | None) -> Plan:
    try:
        package = json.loads(_read(root / "package.json"))
        deps = {**(package.get("dependencies") or {}), **(package.get("devDependencies") or {})}
        script = str((package.get("scripts") or {}).get("test", ""))
    except (ValueError, AttributeError, TypeError):
        raise NoTestSuite("package.json is not valid.") from None
    notes = ["npm install scripts are not run, so packages that compile native code may be missing."]
    files = {"package.json": _read(root / "package.json")}
    lock = _read(root / "package-lock.json", 20_000_000)
    if lock:
        files["package-lock.json"] = lock
    elif (root / "yarn.lock").exists() or (root / "pnpm-lock.yaml").exists():
        notes.append("Only package-lock.json is honoured; versions may differ from the project's lock file.")
    if package.get("workspaces") or any(str(v).startswith(("file:", "link:", "workspace:")) for v in deps.values()):
        raise NoTestSuite("npm workspaces and local package links are not supported yet.")
    npm = ["npm", "ci" if lock else "install", "--ignore-scripts", "--no-audit", "--no-fund"]
    report = None
    if command:
        test = command
        if any(re.search(r"(^|/)jest$", a) for a in test):
            test, report = [*test, "--ci", "--json", f"--outputFile={JEST}"], "jest"
    elif "jest" in deps:
        test, report = ["jest", "--ci", "--json", f"--outputFile={JEST}"], "jest"
    elif "vitest" in deps:
        test, report = ["vitest", "run", "--reporter=junit", f"--outputFile={JUNIT}"], "junit"
    elif script.startswith("node --test"):
        test = ["node", "--test", "--test-reporter=junit", f"--test-reporter-destination={JUNIT}", *script.split()[2:]]
        report = "junit"
    elif script and "no test specified" not in script:
        test = ["npm", "test"]
        notes.append("The test runner's report format is not known; only its exit code is used.")
    else:
        raise NoTestSuite("package.json has no test command.")
    return Plan(NODE_IMAGE, files, [npm] if deps else [], test, report,
                {"PATH": "/deps/node_modules/.bin:/usr/local/bin:/usr/bin:/bin", "CI": "1",
                 "npm_config_cache": "/tmp/npm", "npm_config_update_notifier": "false"},  # noqa: S108 - inside the container
                ("registry.npmjs.org",), notes)


def make_plan(root: Path, command: list[str] | None = None) -> Plan:
    python = any((root / f).is_file() for f in ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini",
                                                "manage.py")) or any(root.glob("requirements*.txt"))
    node = (root / "package.json").is_file()
    if command and command[0].rsplit("/", 1)[-1] in ("npm", "npx", "node", "jest", "vitest") and node:
        return _node(root, command)
    if python or (not node and next(root.rglob("test_*.py"), None)):
        return _python(root, command)
    if node:
        return _node(root, command)
    raise NoTestSuite("No supported test suite was found. Python (pytest) and Node.js projects are supported.")
