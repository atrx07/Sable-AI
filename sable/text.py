"""Small shared text helpers (pluralization for user-facing counts)."""

from __future__ import annotations


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    """``1 file`` / ``2 files`` — never ``1 files`` or ``1 file(s)``."""
    word = singular if int(count) == 1 else (plural_form or f"{singular}s")
    return f"{int(count)} {word}"
