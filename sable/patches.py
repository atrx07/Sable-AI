"""Unified-diff + *** Begin Patch parsing and deterministic application."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


class PatchError(ValueError):
    """Raised when a patch is malformed or does not match its target content."""


@dataclass
class PatchHunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class FilePatch:
    old_path: str | None
    new_path: str | None
    hunks: list[PatchHunk] = field(default_factory=list)
    dialect: str = "unified"

    @property
    def path(self) -> str:
        path = self.new_path or self.old_path
        if not path:
            raise PatchError("Patch has no target path.")
        return path

    @property
    def operation(self) -> str:
        if self.old_path is None:
            return "create"
        if self.new_path is None:
            return "delete"
        return "update"


HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:.*?)(?:\r?\n)?$")


def _header_path(line: str, prefix: str, side: str) -> str | None:
    if not line.startswith(prefix):
        raise PatchError(f"Expected {side} file header.")
    raw = line[len(prefix) :].rstrip("\r\n").split("\t", 1)[0]
    if raw == "/dev/null":
        return None
    if not raw or raw.startswith('"'):
        raise PatchError("Empty and quoted patch paths are not supported.")
    expected = "a/" if side == "old" else "b/"
    return raw[len(expected) :] if raw.startswith(expected) else raw


def _parse_begin_patch(text: str) -> list[FilePatch]:
    """Parse the *** Begin Patch dialect models emit (Codex-style).

    Supported: Add File (``+`` lines), Update File (``@@`` hunks of
    context/-/＋ lines, located by exact context search), Delete File.
    Move/rename is rejected explicitly. Paths go through the same
    workspace-safety checks as unified diffs downstream.
    """
    lines = text.splitlines(keepends=True)
    patches: list[FilePatch] = []
    index = 0
    # Skip leading blank lines / code fences models sometimes add.
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index < len(lines) and lines[index].strip() == "*** Begin Patch":
        index += 1
    saw_end = False
    while index < len(lines):
        line = lines[index].rstrip("\r\n")
        if not line.strip():
            index += 1
            continue
        if line.strip() == "*** End Patch":
            saw_end = True
            index += 1
            break
        match = re.match(r"^\*\*\* (Add|Update|Delete) File:\s*(.+?)\s*$", line)
        if not match:
            if line.startswith("*** Move to:"):
                raise PatchError("Rename patches are not supported; use move_file explicitly.")
            raise PatchError(f"Unexpected patch content at line {index + 1}: {line[:80]}")
        action, path = match.group(1), match.group(2).strip()
        if not path or path.startswith('"') or path == "/dev/null":
            raise PatchError("Empty and quoted patch paths are not supported.")
        if path.startswith(("a/", "b/")):
            path = path[2:]
        index += 1
        if action == "Delete":
            patches.append(FilePatch(path, None, [], dialect="begin"))
            continue
        if action == "Add":
            added: list[tuple[str, str]] = []
            while index < len(lines) and not lines[index].startswith("*** "):
                body = lines[index]
                if not body.startswith("+"):
                    raise PatchError(f"Add File lines must start with '+' (line {index + 1}).")
                added.append(("+", body[1:]))
                index += 1
            if not added:
                raise PatchError(f"Add File patch for {path} has no content lines.")
            hunk = PatchHunk(0, 0, 1, len(added), added)
            patches.append(FilePatch(None, path, [hunk], dialect="begin"))
            continue
        # Update
        hunks: list[PatchHunk] = []
        current: list[tuple[str, str]] = []

        def flush():
            if current:
                old_count = sum(1 for op, _ in current if op in " -")
                new_count = sum(1 for op, _ in current if op in " +")
                hunks.append(PatchHunk(0, old_count, 0, new_count, list(current)))
                current.clear()

        while index < len(lines) and not lines[index].startswith("*** "):
            body = lines[index]
            if body.startswith("@@"):
                flush()
                index += 1
                continue
            if body.startswith("\\ No newline"):
                if current:
                    op, payload = current[-1]
                    current[-1] = (op, payload.rstrip("\r\n"))
                index += 1
                continue
            if not body or body[0] not in " +-":
                raise PatchError(f"Invalid hunk line at line {index + 1}.")
            current.append((body[0], body[1:]))
            index += 1
        flush()
        if not hunks:
            raise PatchError(f"Update File patch for {path} has no hunks.")
        patches.append(FilePatch(path, path, hunks, dialect="begin"))
    if not patches:
        raise PatchError("Patch contains no file changes.")
    paths = [patch.path for patch in patches]
    if len(set(paths)) != len(paths):
        raise PatchError("A patch may target each file only once.")
    _ = saw_end  # End marker optional in the wild; content already validated
    return patches


def parse_unified_diff(text: str) -> list[FilePatch]:
    """Parse a conventional unified diff, rejecting ambiguous extra content."""
    if not isinstance(text, str) or not text.strip():
        raise PatchError("Patch is empty.")
    stripped = text.lstrip()
    if stripped.startswith(
        ("*** Begin Patch", "*** Update File:", "*** Add File:", "*** Delete File:")
    ):
        return _parse_begin_patch(text)
    lines = text.splitlines(keepends=True)
    patches: list[FilePatch] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if (
            line.startswith(
                (
                    "diff --git ",
                    "index ",
                    "new file mode ",
                    "deleted file mode ",
                    "old mode ",
                    "new mode ",
                )
            )
            or not line.strip()
        ):
            index += 1
            continue
        if not line.startswith("--- "):
            raise PatchError(f"Unexpected patch content at line {index + 1}: {line.rstrip()[:80]}")
        old_path = _header_path(line, "--- ", "old")
        index += 1
        if index >= len(lines):
            raise PatchError("Patch is missing its new-file header.")
        new_path = _header_path(lines[index], "+++ ", "new")
        index += 1
        if old_path is None and new_path is None:
            raise PatchError("Both patch paths cannot be /dev/null.")
        if old_path and new_path and old_path != new_path:
            raise PatchError("Rename patches are not supported; use move_file explicitly.")
        file_patch = FilePatch(old_path, new_path)
        while index < len(lines) and lines[index].startswith("@@ "):
            match = HUNK_HEADER.match(lines[index])
            if not match:
                raise PatchError(f"Malformed hunk header at line {index + 1}.")
            old_start, old_count, new_start, new_count = (
                int(match.group(1)),
                int(match.group(2) or "1"),
                int(match.group(3)),
                int(match.group(4) or "1"),
            )
            hunk = PatchHunk(old_start, old_count, new_start, new_count)
            index += 1
            old_seen = new_seen = 0
            while old_seen < old_count or new_seen < new_count:
                if index >= len(lines):
                    raise PatchError("Hunk ended before its declared line counts were satisfied.")
                body = lines[index]
                if body.startswith("\\ No newline at end of file"):
                    if not hunk.lines:
                        raise PatchError("No-newline marker has no preceding patch line.")
                    op, payload = hunk.lines[-1]
                    hunk.lines[-1] = (op, payload.rstrip("\r\n"))
                    index += 1
                    continue
                if not body or body[0] not in " +-":
                    raise PatchError(f"Invalid hunk line at line {index + 1}.")
                op, payload = body[0], body[1:]
                hunk.lines.append((op, payload))
                old_seen += op in " -"
                new_seen += op in " +"
                if old_seen > old_count or new_seen > new_count:
                    raise PatchError("Hunk contains more lines than its header declares.")
                index += 1
            if index < len(lines) and lines[index].startswith("\\ No newline at end of file"):
                if not hunk.lines:
                    raise PatchError("No-newline marker has no preceding patch line.")
                op, payload = hunk.lines[-1]
                hunk.lines[-1] = (op, payload.rstrip("\r\n"))
                index += 1
            file_patch.hunks.append(hunk)
        if not file_patch.hunks:
            raise PatchError(f"Patch for {file_patch.path} has no hunks.")
        patches.append(file_patch)
    if not patches:
        raise PatchError("Patch contains no file changes.")
    paths = [patch.path for patch in patches]
    if len(set(paths)) != len(paths):
        raise PatchError("A patch may target each file only once.")
    return patches


def apply_file_patch(patch: FilePatch, original: str | None) -> str | None:
    """Apply one parsed file patch to text after validating every context line."""
    if patch.operation == "create":
        if original is not None:
            raise PatchError(f"Create target already exists: {patch.path}")
        source: list[str] = []
    else:
        if original is None:
            raise PatchError(f"Patch target does not exist: {patch.path}")
        source = original.splitlines(keepends=True)

    if patch.dialect == "begin" and patch.operation == "delete":
        return None
    if patch.dialect == "begin" and patch.operation == "update":
        # No line numbers in this dialect: locate each hunk by exact
        # context/deletion sequence; it must match exactly once.
        result_lines = list(source)
        for hunk_number, hunk in enumerate(patch.hunks, 1):
            needle = [payload for op, payload in hunk.lines if op in " -"]
            replacement = [payload for op, payload in hunk.lines if op in " +"]
            if not needle:
                # Pure insertion: append at end of file.
                result_lines.extend(replacement)
                continue
            matches = [
                start
                for start in range(0, len(result_lines) - len(needle) + 1)
                if result_lines[start : start + len(needle)] == needle
            ]
            if not matches:
                raise PatchError(
                    f"Context mismatch in {patch.path} hunk {hunk_number}: context block not found."
                )
            if len(matches) > 1:
                raise PatchError(
                    f"Ambiguous context in {patch.path} hunk {hunk_number}: "
                    f"matches {len(matches)} locations; add more context lines."
                )
            start = matches[0]
            result_lines[start : start + len(needle)] = replacement
        return "".join(result_lines)

    output: list[str] = []
    cursor = 0
    for hunk_number, hunk in enumerate(patch.hunks, 1):
        old_index = 0 if hunk.old_start == 0 else hunk.old_start - 1
        new_index = 0 if hunk.new_start == 0 else hunk.new_start - 1
        if old_index < cursor:
            raise PatchError(f"Overlapping or out-of-order hunk {hunk_number} for {patch.path}.")
        if old_index > len(source):
            raise PatchError(f"Hunk {hunk_number} starts beyond the end of {patch.path}.")
        output.extend(source[cursor:old_index])
        cursor = old_index
        if new_index != len(output):
            raise PatchError(f"Invalid new-file start in hunk {hunk_number} for {patch.path}.")
        for op, payload in hunk.lines:
            if op in " -":
                if cursor >= len(source) or source[cursor] != payload:
                    actual = "<EOF>" if cursor >= len(source) else source[cursor].rstrip("\r\n")
                    raise PatchError(
                        f"Context mismatch in {patch.path} hunk {hunk_number}: "
                        f"expected {payload.rstrip()!r}, found {actual!r}."
                    )
                if op == " ":
                    output.append(source[cursor])
                cursor += 1
            else:
                output.append(payload)
    output.extend(source[cursor:])
    updated = "".join(output)
    if patch.operation == "delete":
        if updated:
            raise PatchError(f"Delete patch did not remove all content from {patch.path}.")
        return None
    return updated
