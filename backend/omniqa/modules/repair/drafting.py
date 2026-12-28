"""Builds a unified diff from the exact-text edits that the repair agent returns."""

import difflib
import re
from collections.abc import Container

from ...agents.contracts import PatchProposal
from ...core.errors import Invalid
from .review import is_test

_NAME = re.compile(r"[\w@+.()\[\]-]+(/[\w@+.()\[\]-]+)*")


def diff_file(path: str, old: str | None, new: str) -> str:
    out = []
    for line in difflib.unified_diff((old or "").splitlines(keepends=True), new.splitlines(keepends=True),
                                     "/dev/null" if old is None else f"a/{path}", f"b/{path}"):
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


def to_patch(p: PatchProposal, files: dict[str, str]) -> str:
    """`files` holds the original text of every file the agent was allowed to edit."""
    changed = dict(files)
    for e in p.edits:
        if e.path not in changed:
            raise Invalid(f"The proposal edits a file it was not given: {e.path[:200]}")
        if not e.old_text or changed[e.path].count(e.old_text) != 1:
            raise Invalid(f"The proposal does not match {e.path}")
        changed[e.path] = changed[e.path].replace(e.old_text, e.new_text)
    parts = [diff_file(path, files[path], text) for path, text in changed.items() if text != files[path]]
    if not parts:
        raise Invalid("The proposal changes nothing")
    for f in p.new_files:
        parts.append(diff_file(f.path, None, new_test(f.path, f.content, files)))
    return "".join(parts)


def new_test(path: str, content: str, known: Container[str]) -> str:
    """The content of a new test file, if this is one."""
    if not _NAME.fullmatch(path) or ".." in path.split("/") or not is_test(path) or path in known:
        raise Invalid(f"A proposal may only add new test files: {path[:200]}")
    return content if content.endswith("\n") else content + "\n"
