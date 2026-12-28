"""Bounded, JSON-friendly repository context models."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from ..config import redact_secrets


@dataclass(frozen=True)
class SymbolInfo:
    file: str
    line: int
    end_line: int
    kind: str
    qualified_name: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContextItem:
    path: str
    reasons: tuple[str, ...]
    score: int
    characters: int
    # Bounded data summary for seedable data files (CSV/TSV header, row
    # count, sample rows). Empty for ordinary code files, whose content
    # the model reads through tools.
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        if not self.snippet:
            data.pop("snippet", None)
        return data


@dataclass
class RepositoryContext:
    workspace_root: str
    current_working_directory: str
    git: dict[str, Any] = field(default_factory=dict)
    languages: list[str] = field(default_factory=list)
    framework: str = "unknown"
    package_manager: str = "unknown"
    manifests: list[str] = field(default_factory=list)
    major_directories: list[str] = field(default_factory=list)
    entry_points: list[str] = field(default_factory=list)
    test_files: list[str] = field(default_factory=list)
    recently_changed_files: list[str] = field(default_factory=list)
    recent_commits: list[str] = field(default_factory=list)
    symbols: list[SymbolInfo] = field(default_factory=list)
    imports: dict[str, list[str]] = field(default_factory=dict)
    importers: dict[str, list[str]] = field(default_factory=dict)
    test_relationships: dict[str, list[str]] = field(default_factory=dict)
    module_summaries: dict[str, str] = field(default_factory=dict)
    syntax_errors: list[str] = field(default_factory=list)
    repository_map: str = ""
    files: list[str] = field(default_factory=list)
    files_considered: int = 0
    files_indexed: int = 0
    truncated: bool = False
    duration_ms: int = 0

    def to_dict(self, *, include_symbols: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "workspace_root": self.workspace_root,
            "current_working_directory": self.current_working_directory,
            "git": dict(self.git),
            "languages": list(self.languages),
            "framework": self.framework,
            "package_manager": self.package_manager,
            "manifests": list(self.manifests),
            "major_directories": list(self.major_directories),
            "entry_points": list(self.entry_points),
            "test_files": list(self.test_files),
            "recently_changed_files": list(self.recently_changed_files),
            "recent_commits": list(self.recent_commits),
            "imports": {key: list(value) for key, value in self.imports.items()},
            "importers": {key: list(value) for key, value in self.importers.items()},
            "test_relationships": {
                key: list(value) for key, value in self.test_relationships.items()
            },
            "module_summaries": dict(self.module_summaries),
            "syntax_errors": list(self.syntax_errors),
            "repository_map": self.repository_map,
            "files_considered": self.files_considered,
            "files_indexed": self.files_indexed,
            "truncated": self.truncated,
            "duration_ms": self.duration_ms,
        }
        if include_symbols:
            data["symbols"] = [symbol.to_dict() for symbol in self.symbols]
        return data


@dataclass
class ContextSelection:
    request: str
    items: list[ContextItem]
    repository_map: str
    files_considered: int
    character_budget: int
    characters_used: int
    truncated: bool
    duration_ms: int
    git: dict[str, Any] = field(default_factory=dict)
    # Deterministic request intent: no_files | enumeration | broad | normal.
    intent: str = "normal"
    intent_matched: str = ""
    # True when broad/enumeration intent could not seed every file
    # (workspace above the small-workspace threshold or budget-capped).
    coverage_partial: bool = False
    # Every workspace file when the list is small enough to carry
    # (coverage accounting); empty for large workspaces, where only
    # files_considered is authoritative.
    all_files: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "files_considered": self.files_considered,
            "files_selected": len(self.items),
            "character_budget": self.character_budget,
            "characters_used": self.characters_used,
            "approximated_tokens": (self.characters_used + 3) // 4,
            "truncated": self.truncated,
            "duration_ms": self.duration_ms,
            "git": dict(self.git),
            "intent": self.intent,
            "intent_matched": self.intent_matched,
            "coverage_partial": self.coverage_partial,
            "all_files": list(self.all_files),
        }

    def _git_block_lines(self) -> list[str]:
        """Deterministic git state for the prompt.

        Remote URLs are never rendered — only whether a remote is configured.
        """
        git = self.git or {}
        if not git.get("present"):
            return ["GIT STATE", "- not a Git repository"]
        lines = ["GIT STATE"]
        lines.append(f"- branch: {git.get('branch') or '(detached HEAD)'}")
        head = str(git.get("head") or "")[:12]
        lines.append(f"- HEAD: {head or 'unknown'}")
        for key in ("staged", "unstaged", "untracked"):
            paths = [str(path) for path in list(git.get(key) or [])]
            shown = paths[:10]
            suffix = f" (+{len(paths) - len(shown)} more)" if len(paths) > len(shown) else ""
            lines.append(f"- {key}: [{', '.join(shown)}]{suffix}")
        if git.get("remote"):
            upstream = git.get("upstream")
            if upstream:
                ahead = git.get("ahead")
                behind = git.get("behind")
                counts = (
                    f" (ahead {ahead}, behind {behind})"
                    if isinstance(ahead, int) and isinstance(behind, int)
                    else ""
                )
                lines.append(f"- remote: origin configured; upstream {upstream}{counts}")
            else:
                lines.append("- remote: origin configured; no upstream branch")
        else:
            lines.append("- remote: no remote named 'origin' configured")
        return lines

    def render_for_prompt(self) -> str:
        lines = ["DETERMINISTIC_REPOSITORY_CONTEXT", self.repository_map]
        if self.intent == "no_files":
            lines.append(
                "The user explicitly asked for an answer without reading files. "
                "Do not use file-reading tools for this request; answer from "
                "general knowledge and the conversation, and say so if the "
                "question cannot be answered that way."
            )
            return redact_secrets("\n".join(lines))
        lines.extend(self._git_block_lines())
        if self.intent in {"broad", "enumeration"}:
            if self.coverage_partial:
                lines.append(
                    f"Coverage: PARTIAL. The request asks for whole-project scope "
                    f"but only {len(self.items)} of {self.files_considered} files are "
                    "seeded below. Read more files with tools before claiming "
                    "full coverage, or state the partial coverage explicitly."
                )
            else:
                lines.append(
                    f"Coverage: all {self.files_considered} workspace files are "
                    "seeded below (data files include header/row summaries). "
                    "Read code files with tools for their contents."
                )
        lines.append("Relevant files:")
        for item in self.items:
            lines.append(f"- {item.path} ({'; '.join(item.reasons)})")
            if item.snippet:
                lines.extend(f"    {line}" for line in item.snippet.splitlines())
        lines.append(
            f"Budget: {self.characters_used}/{self.character_budget} chars; "
            f"considered={self.files_considered}; selected={len(self.items)}; truncated={self.truncated}."
        )
        return redact_secrets("\n".join(lines))
