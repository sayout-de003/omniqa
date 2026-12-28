"""Checks a unified diff before anything applies it, and spots patches that hide a failure instead of fixing it."""

import os
import re
import subprocess
from pathlib import Path, PurePosixPath

MAX_PATCH_BYTES = 1024 * 1024


class PatchRejected(Exception):
    pass


def _clean(path: str) -> str:
    path = path.split("\t")[0].strip()
    if path.startswith('"'):
        raise PatchRejected("Quoted file names are not supported.")
    return path


def check_patch(patch: str) -> list[str]:
    """Returns the touched paths. Refuses anything that could write outside the project or is not plain text."""
    if not patch.strip():
        raise PatchRejected("The patch is empty.")
    if len(patch.encode()) > MAX_PATCH_BYTES:
        raise PatchRejected("The patch is too large.")
    if re.search(r"^(GIT binary patch|Binary files )", patch, re.M):
        raise PatchRejected("Binary changes are not supported.")
    if re.search(r"^(?:new file |deleted file |old |new )?mode (?:120000|160000)|^index \S+ (?:120000|160000)", patch, re.M):
        raise PatchRejected("Symbolic links and submodules are not supported.")
    names = [_clean(m[1]) for m in re.finditer(r"^(?:---|\+\+\+) (.+)$", patch, re.M)]
    names += [_clean(m[1]) for m in re.finditer(r"^(?:rename|copy) (?:from|to) (.+)$", patch, re.M)]
    paths = set()
    for n in names:
        if n == "/dev/null":
            continue
        p = re.sub(r"^[ab]/", "", n)
        parts = PurePosixPath(p).parts
        if not parts or p.startswith("/") or ".." in parts or ".git" in parts or "\\" in p:
            raise PatchRejected(f"The patch touches a path that is not allowed: {p[:100]}")
        paths.add(p)
    if not paths:
        raise PatchRejected("The patch does not name any file.")
    return sorted(paths)


def apply_patch(root: Path, patch: str) -> list[str]:
    """`git apply` edits text only. It refuses to write through symlinks or outside `root`."""
    paths = check_patch(patch)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(root.parent), "LC_ALL": "C",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           # Otherwise git may find an enclosing repository and silently skip files outside its subfolder.
           "GIT_CEILING_DIRECTORIES": str(root.parent)}
    text = patch if patch.endswith("\n") else patch + "\n"
    r = subprocess.run(["git", "apply", "--whitespace=nowarn", "-p1", "-"], cwd=root, env=env, timeout=60,  # noqa: S603, S607
                       input=text.encode(), capture_output=True)
    if r.returncode != 0:
        raise PatchRejected("The patch does not apply: " + r.stderr.decode(errors="replace").strip()[-500:])
    return paths


_TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec|e2e)/|(^|/)[\w.]*Tests?/|(^|/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$|(^|/)conftest\.py$"
                        r"|Tests?(Case)?\.(java|kt|cs|php)$|IT\.java$")
_SKIP = re.compile(r"@(pytest\.mark\.(skip|xfail)|unittest\.skip)|\bpytest\.(skip|xfail)\(|\b(it|test|describe)\.(skip|todo)\b|\bx(it|describe)\(|@(Disabled|Ignore)\b"
                   r"|\bt\.Skip(f|Now)?\(|\[(Fact|Theory)\s*\(.*Skip\s*=|\[Ignore\b|markTest(Skipped|Incomplete)|#\[\s*ignore|->\s*(skip|todo)\s*\(")
_ASSERT = re.compile(r"\bassert\b|\bexpect\s*\(|\.assert\w+\(|\bself\.assert\w+\(|\bassert\w*!?\s*\(|\bAssert\w*[.:]|\.Should\(|->assert\w+\(|\brequire\.\w+\(t\b"
                     r"|\bt\.(Error|Fatal|Fail)\w*\(")
_SWALLOW = re.compile(r"except(\s+(Base)?Exception)?(\s+as\s+\w+)?:\s*(pass)?\s*$|catch\s*(\([^)]*\))?\s*\{\s*\}|^\+\s*_\s*=\s*err\b|if\s+err\s*!=\s*nil\s*\{\s*\}"
                      r"|\)\s*\.ok\(\)\s*;|Err\(_\)\s*=>\s*(\(\)|\{\s*\})")
_DISABLED = re.compile(r"#\s*(noqa|type:\s*ignore|nosec)|eslint-disable|@ts-(ignore|nocheck|expect-error)|@SuppressWarnings|//\s*nolint|#!?\[\s*allow\("
                       r"|#pragma\s+warning\s+disable|@phpstan-ignore|@psalm-suppress")


def weakening(patch: str) -> list[str]:
    """Reasons a reviewer should distrust the patch. Judged on changed lines only, so these are hints."""
    out: list[str] = []
    path, removed, added = "", 0, 0

    def close():
        if path and _TEST_PATH.search(path) and removed > added:
            out.append(f"{path}: removes {removed - added} assertion(s)")

    for line in patch.splitlines():
        if line.startswith("--- "):
            close()
            path, removed, added = re.sub(r"^a/", "", _clean(line[4:])), 0, 0
        elif line.startswith("+++ "):
            new = _clean(line[4:])
            if new == "/dev/null" and _TEST_PATH.search(path):
                out.append(f"{path}: deletes a test file")
            elif new != "/dev/null":
                path = re.sub(r"^b/", "", new)
        elif line.startswith("-"):
            removed += bool(_ASSERT.search(line))
        elif line.startswith("+"):
            added += bool(_ASSERT.search(line))
            if _SKIP.search(line):
                out.append(f"{path}: skips a test")
            if _SWALLOW.search(line):
                out.append(f"{path}: may swallow an error")
            if _DISABLED.search(line):
                out.append(f"{path}: switches off a checker")
    close()
    return list(dict.fromkeys(out))
