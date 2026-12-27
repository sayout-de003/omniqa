"""Apply a unified diff to file contents held in memory, for commits made through the GitHub API.

Strict on purpose: every context and removed line must match exactly at the stated position. The text committed is then
the text that was reviewed and verified.
"""

import re
from collections.abc import Callable

from ..core.errors import Conflict, Invalid

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _name(line: str) -> str | None:
    name = line[4:].split("\t")[0].strip()
    return None if name == "/dev/null" else re.sub(r"^[ab]/", "", name)


def apply_unified_diff(patch: str, read: Callable[[str], str]) -> dict[str, str | None]:
    """path -> new text, or None when the file is deleted. `read` returns the current text of a path."""
    if re.search(r"^(rename|copy) (from|to) |^GIT binary patch|^Binary files ", patch, re.M):
        raise Invalid("Renames, copies and binary changes are not supported in repair patches.")
    out: dict[str, str | None] = {}
    lines = patch.split("\n")
    i = 0
    while i < len(lines):
        if not (lines[i].startswith("--- ") and i + 1 < len(lines) and lines[i + 1].startswith("+++ ")):
            i += 1
            continue
        old, new = _name(lines[i]), _name(lines[i + 1])
        i += 2
        path = new or old
        if path is None or (old and new and old != new):
            raise Invalid("The patch has a file header that cannot be used.")
        if path in out:
            raise Invalid(f"The patch changes {path} twice.")
        source = read(old).split("\n") if old else []
        result: list[str] = []
        at = 0  # lines of `source` already handled
        no_newline = old_no_newline = False
        while i < len(lines) and (m := _HUNK.match(lines[i])):
            start, old_left, new_left = int(m[1]), int(m[2] or 1), int(m[4] or 1)
            i += 1
            begin = start - 1 if old_left else start
            if begin < at or begin > len(source):
                raise Conflict(f"The patch does not match {path}.")
            result += source[at:begin]
            at = begin
            while old_left > 0 or new_left > 0:
                if i >= len(lines):
                    raise Invalid("The patch ends in the middle of a change.")
                mark, text = lines[i][:1] or " ", lines[i][1:]
                i += 1
                if mark == "\\":
                    old_no_newline = True
                    continue
                if mark in " -":
                    if at >= len(source) or source[at] != text:
                        raise Conflict(f"The patch does not match {path} at line {at + 1}.")
                    at += 1
                    old_left -= 1
                if mark in " +":
                    result.append(text)
                    new_left -= 1
                if mark not in " -+":
                    raise Invalid("The patch contains a line that cannot be read.")
            if i < len(lines) and lines[i].startswith("\\"):
                no_newline = lines[i - 1][:1] in "+ "
                old_no_newline = old_no_newline or not no_newline
                i += 1
        if new is None:
            out[path] = None
            continue
        result += source[at:]
        text = "\n".join(result)
        if old is None and not no_newline:
            text += "\n"
        elif no_newline:
            text = text.removesuffix("\n")
        elif old_no_newline and text:
            text += "\n"  # the old last line had no newline and the new one does
        out[path] = text
    if not out:
        raise Invalid("The patch does not name any file.")
    return out
