"""Deterministic context-intent detection for a user request.

The context engine used to rely on keyword scoring alone, so
"audit the full project" seeded 3 of 12 files while a structured
"for each of the 6 CSV files..." seeded 12 of 12, and
"without reading any files" still seeded 5. Intent is therefore
classified explicitly, with conservative patterns:

- ``no_files``: the user explicitly forbids reading files. Wins over
  every other intent (negation is an instruction, not a topic).
- ``enumeration``: structured per-file enumeration ("for each of the
  6 CSV files", "list every file").
- ``broad``: whole-project audit/review/overview or all/every-file
  scope.
- ``normal``: everything else; keyword scoring decides.

Patterns require an explicit scope word, so "audit the auth module"
or "explain this file" stay ``normal``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_NO_FILES_PATTERNS = (
    r"\bwithout\s+(?:reading|opening|looking\s+at|inspecting|checking)\s+(?:any\s+|the\s+)?files?\b",
    r"\b(?:do\s+not|don't|dont|never)\s+(?:read|open|look\s+at|inspect|check)\s+(?:any\s+|the\s+)?files?\b",
    r"\bno\s+file\s+(?:reading|access|inspection)\b",
    r"\bwithout\s+(?:reading|opening|looking\s+at)\s+(?:anything|the\s+(?:project|repo|codebase))\b",
)

_ENUMERATION_PATTERNS = (
    r"\bfor\s+each\s+(?:of\s+the\s+)?(?:\d+\s+)?(?:[\w.-]+\s+)?files?\b",
    r"\beach\s+of\s+the\s+(?:\d+\s+)?(?:[\w.-]+\s+)?files?\b",
    r"\bfor\s+every\s+(?:[\w.-]+\s+)?file\b",
    r"\blist\s+(?:all|every)\s+(?:the\s+)?files?\b",
    r"\bper[-\s]file\b",
)

_BROAD_PATTERNS = (
    # audit/review/... the full|whole|entire|complete project|repo|...
    r"\b(?:audit|review|analy[sz]e|examine|inspect|assess|evaluate|summari[sz]e|explain|describe|overview\s+of)\b[^.?!]{0,40}?\b(?:full|whole|entire|complete)\s+(?:project|repo|repository|codebase|workspace|code)\b",
    # full|whole|entire|complete audit|review|overview
    r"\b(?:full|whole|entire|complete)\s+(?:audit|review|overview|analysis|assessment)\b",
    # audit/review/... this|the project|repo|codebase (no narrower target)
    r"\b(?:audit|review|analy[sz]e|examine|inspect|assess|evaluate)\s+(?:this|the|my)\s+(?:project|repo|repository|codebase|workspace)\b",
    # all|every file(s), read all/everything
    r"\b(?:all|every)\s+(?:the\s+)?files?\b",
    r"\bread\s+(?:all|every|everything)\b",
    r"\bwhole\s+(?:project|repo|repository|codebase|workspace)\b",
    r"\bentire\s+(?:project|repo|repository|codebase|workspace)\b",
    r"\bproject\s+overview\b",
    r"\boverview\s+of\s+(?:this|the|my)\s+(?:project|repo|repository|codebase|workspace)\b",
)


@dataclass(frozen=True)
class ContextIntent:
    kind: str  # "no_files" | "enumeration" | "broad" | "normal"
    matched: str = ""

    @property
    def wants_all_files(self) -> bool:
        return self.kind in {"broad", "enumeration"}

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "matched": self.matched}


def classify_context_intent(request: str) -> ContextIntent:
    text = " ".join(str(request or "").lower().split())
    for kind, patterns in (
        ("no_files", _NO_FILES_PATTERNS),
        ("enumeration", _ENUMERATION_PATTERNS),
        ("broad", _BROAD_PATTERNS),
    ):
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return ContextIntent(kind, match.group(0)[:80])
    return ContextIntent("normal")
