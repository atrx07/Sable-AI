"""Deterministic action-intent classification for a user request.

Bucket 4 evidence: a read-only CSV-stats question in build mode left a
``get_stats.py`` scratch script in the workspace, because nothing told
the agent the task was a question. Intent is therefore classified
explicitly and conservatively:

- ``mutate``: the user explicitly asks to create/edit/fix/delete/run
  something, or to execute a stored plan ("do it"). Explicit mutation
  always wins — a question that also says "fix it" is a fix task.
- ``read_only``: audit/review/explain/question/stats intent with no
  explicit mutation request. Write tools are withheld for the task.
- ``neutral``: everything else (greetings, vague prompts); normal
  build-mode rules apply.

False positives are the dangerous direction (blocking a real edit), so
``read_only`` requires a clear question/audit signal and the absence
of any explicit mutation verb phrase.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Explicit mutation requests. Verb must be an instruction, not a topic:
# "fix the bug", "create a file", "please update X". Bare nouns and
# hypotheticals ("what would you change?") do not match because the
# read-only check runs only when no pattern here matches, and question
# forms below are checked against these first.
_MUTATE_PATTERNS = (
    r"\b(?:please\s+)?(?:create|write|edit|modify|update|fix|add|remove|delete|rename|move|copy|implement|refactor|generate|build|make|change|replace|append|insert|patch|rewrite|set\s+up|install|run|execute|commit|push|revert|undo)\b[^.?!]{0,60}",
    r"\bdo\s+it\b",
    r"\bgo\s+ahead\b",
    r"\bproceed\b",
    r"\bapply\s+(?:the|that|this|your)\s+(?:plan|fix|change|patch)\b",
    r"\bexecute\s+(?:the|that|this|your)\s+plan\b",
)

# Words that make a leading verb a question topic, not an instruction:
# "how do I create...", "what does this fix do", "should I delete".
_QUESTION_PREFIX = re.compile(
    r"^\s*(?:what|why|how|when|where|which|who|should|would|could|can|is|are|does|do)\b"
)

_READ_ONLY_PATTERNS = (
    r"\b(?:audit|review|analy[sz]e|examine|inspect|assess|evaluate)\b",
    r"\b(?:explain|describe|summari[sz]e|overview)\b",
    r"\b(?:what|why|how|when|where|which|who)\b.*?\?",
    r"\b(?:tell|show|give|list|report)\s+(?:me\s+)?(?:the|a|an|all|each|every)?\b",
    r"\bfor\s+each\s+(?:of\s+the\s+)?(?:\d+\s+)?(?:[\w.-]+\s+)?files?\b",
    r"\b(?:stats|statistics|header|row\s+count|total\s+pnl|sum\s+of)\b",
    r"\b(?:don'?t|do\s+not|never)\s+(?:change|edit|modify|write|touch|create)\b",
    r"\bread[-\s]only\b",
    r"\bjust\s+(?:checking|asking|curious|looking)\b",
)


@dataclass(frozen=True)
class ActionIntent:
    kind: str  # "read_only" | "mutate" | "neutral"
    matched: str = ""

    @property
    def read_only(self) -> bool:
        return self.kind == "read_only"

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "matched": self.matched}


def classify_action_intent(request: str) -> ActionIntent:
    text = " ".join(str(request or "").lower().split())
    if not text:
        return ActionIntent("neutral")
    # "do it" / plan execution is always a mutation instruction.
    for pattern in _MUTATE_PATTERNS[1:]:
        match = re.search(pattern, text)
        if match:
            return ActionIntent("mutate", match.group(0)[:80])
    mutate = None
    for candidate in re.finditer(_MUTATE_PATTERNS[0], text):
        # "explain how to fix X" — the verb is a topic, not an order.
        preceding = text[max(0, candidate.start() - 24) : candidate.start()]
        if re.search(r"\b(?:how\s+to|how\s+do\s+i|ways?\s+to|steps?\s+to)\s*$", preceding):
            continue
        mutate = candidate
        break
    read_only_match = None
    for pattern in _READ_ONLY_PATTERNS:
        read_only_match = re.search(pattern, text)
        if read_only_match:
            break
    if mutate:
        # A mutation verb inside a question ("how do I create X?",
        # "what would you change?") is a topic, not an instruction,
        # unless the request also contains a separate imperative
        # sentence after the question.
        if _QUESTION_PREFIX.search(text) and "?" in text:
            after_question = text.split("?", 1)[1]
            if not re.search(_MUTATE_PATTERNS[0], after_question):
                if read_only_match:
                    return ActionIntent("read_only", read_only_match.group(0)[:80])
                return ActionIntent("neutral")
        # "audit ... and fix ..." — explicit fix wins over audit.
        return ActionIntent("mutate", mutate.group(0)[:80])
    if read_only_match:
        return ActionIntent("read_only", read_only_match.group(0)[:80])
    return ActionIntent("neutral")
