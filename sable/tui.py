"""Full-screen TUI frontend for Sable (prompt_toolkit).

The TUI is a presentation shell only: it owns a classic ``CLI`` instance,
routes slash commands through the existing dispatch, runs tasks through the
existing orchestrator on a worker thread, and renders structured runtime
events/results into activity/reply/report zones. No engine logic lives here;
the contract it consumes is documented in docs/ui-protocol.md so a future
Node.js frontend can mirror it.

Classic mode remains the fallback for --plain/--quiet/--json/--classic,
non-TTY streams, NO_COLOR/TERM=dumb, and missing prompt_toolkit.
"""

from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition, has_focus
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import (
    ConditionalContainer,
    Dimension,
    Float,
    FloatContainer,
    FormattedTextControl,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.processors import ConditionalProcessor, PasswordProcessor
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Button, Frame

from . import cli_settings
from .capabilities import ApprovalDecision, CapabilityRequest
from .config import redact_secrets
from .markdown_render import markdown_fragments
from .presentation import ANSI_PATTERN, PlainRenderer
from .ui import SLASH_COMMANDS

AMBER = "#ffb000"
DIM_GREY = "#9a9a9a"  # normal neutral grey, no warm cast
NEUTRAL_WHITE = "#f2f2f2"
PANEL = "#1c1c1c"
CHATBOX_BG = "#2a2a2a"  # slight neutral grey, no brown/amber slab
SPINE = "#777777"
MODE_COLORS = {"build": "#5aa2ff", "plan": "#4fd8e8", "yolo": "#ff5a5a"}
MODE_LABELS = {"build": "Build", "plan": "Plan", "yolo": "Yolo"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
CHATBOX_MIN_ROWS = 4  # status strip + at least 3 input rows, never squeezed
DIVIDER_GREY = "#555555"  # thin neutral divider above the chatbox zone
CHATBOX_MAX_INPUT_ROWS = 7
MAX_TRANSCRIPT_LINES = 4000
MAX_FILE_COMPLETIONS = 500
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".tox", "dist", "build"}


def cycle_mode(mode: str) -> str:
    """Shift+Tab cycles plan<->build only; yolo is explicit via /mode yolo."""
    return "plan" if str(mode).lower() == "build" else "build"


def fuzzy_filter(query: str, commands=SLASH_COMMANDS) -> list[tuple]:
    """Subsequence fuzzy match over command name + description."""
    needle = query.strip().lower().lstrip("/")
    if not needle:
        return list(commands)
    scored: list[tuple[int, tuple]] = []
    for command in commands:
        haystack = f"{command[0]} {command[2]}".lower()
        pos = 0
        score = 0
        for char in needle:
            found = haystack.find(char, pos)
            if found < 0:
                break
            score += found - pos
            pos = found + 1
        else:
            scored.append((score, command))
    scored.sort(key=lambda item: (item[0], item[1][0]))
    return [command for _score, command in scored]


SLASH_SUGGESTION_LIMIT = 8


def slash_suggestions(text: str, commands=SLASH_COMMANDS) -> list[tuple]:
    """Closest slash-command matches for chatbox text, best first.

    Only while typing the command word itself (leading ``/``, no space
    or newline yet). Prefix matches rank first, then fuzzy matches over
    name + description; the list trims as each letter is typed.
    """
    if not text.startswith("/") or " " in text or "\n" in text:
        return []
    query = text[1:].lower()
    if not query:
        return list(commands)[:SLASH_SUGGESTION_LIMIT]
    prefix = [command for command in commands if command[0].startswith(query)]
    prefix.sort(key=lambda command: (len(command[0]), command[0]))

    def name_subsequence(name: str) -> bool:
        pos = 0
        for char in query:
            found = name.find(char, pos)
            if found < 0:
                return False
            pos = found + 1
        return True

    # Fuzzy over names only: description matches ("/mo" -> /usage via
    # "Model calls...") pollute the list instead of trimming it.
    rest = [
        command for command in commands if command not in prefix and name_subsequence(command[0])
    ]
    rest.sort(key=lambda command: (len(command[0]), command[0]))
    return (prefix + rest)[:SLASH_SUGGESTION_LIMIT]


def slash_move(index: int, delta: int, count: int) -> int:
    """Wrap-around selection movement for the suggestion list."""
    if count <= 0:
        return 0
    return (index + delta) % count


def approval_decision_for_key(key: str) -> ApprovalDecision | None:
    return {
        "a": ApprovalDecision.ALLOW_ONCE,
        "s": ApprovalDecision.ALLOW_SESSION,
        "d": ApprovalDecision.DENY,
        "escape": ApprovalDecision.DENY,
        "c-c": ApprovalDecision.DENY,
        "enter": ApprovalDecision.DENY,
    }.get(key)


class ScrollState:
    """Transcript scroll/follow logic over exact physical (wrapped) lines.

    Why not Window.vertical_scroll? With wrap_lines=True prompt_toolkit
    clamps vertical_scroll so the control's cursor stays visible, and a
    FormattedTextControl without a cursor position reports Point(0, 0) —
    so every scroll offset was clamped back to the top and the transcript
    never visibly moved (1D bug). The TUI therefore pre-wraps to the exact
    terminal width and renders only the visible slice; this state machine
    owns the offset into those physical lines.
    """

    def __init__(self) -> None:
        self.offset = 0
        self.follow = True
        self.new_activity = False
        self.content_height = 0
        self.viewport_height = 20

    @property
    def max_offset(self) -> int:
        return max(0, self.content_height - max(1, self.viewport_height))

    def _clamp(self) -> None:
        self.offset = max(0, min(self.offset, self.max_offset))
        if self.offset >= self.max_offset:
            self.follow = True
            self.new_activity = False

    def on_content(self, content_height: int, viewport_height: int) -> None:
        grew = int(content_height) > self.content_height
        self.content_height = max(0, int(content_height))
        self.viewport_height = max(1, int(viewport_height))
        if self.follow:
            self.offset = self.max_offset
            self.new_activity = False
        else:
            self._clamp()
            # Only genuinely new content raises the indicator; merely
            # scrolling up (or a resize re-sync) must not.
            if grew and self.offset < self.max_offset:
                self.new_activity = True

    def scroll_by(self, delta: int) -> None:
        if delta < 0:
            self.follow = False
        self.offset += int(delta)
        self._clamp()
        if self.offset < self.max_offset:
            self.follow = False

    def page(self, direction: int) -> None:
        self.scroll_by(direction * max(1, self.viewport_height - 2))

    def to_top(self) -> None:
        self.offset = 0
        self.follow = False if self.max_offset else True
        self._clamp()

    def to_bottom(self) -> None:
        self.offset = self.max_offset
        self.follow = True
        self.new_activity = False


Fragment = tuple[str, str]
_ATOM = re.compile(r"\s+|\S+")
_MARKER = re.compile(r"^(▎\s)([•◇◆]|\d{1,3}[.)]|│)\s")


def _fragment_width(fragments: list[Fragment]) -> int:
    return sum(get_cwidth(text) for _style, text in fragments)


def _trim_trailing_space(fragments: list[Fragment]) -> list[Fragment]:
    out = list(fragments)
    while out and out[-1][1].strip() == "":
        out.pop()
    if out and out[-1][1] != out[-1][1].rstrip():
        out[-1] = (out[-1][0], out[-1][1].rstrip())
    return out


def wrap_fragment_line(line: list[Fragment], width: int) -> list[list[Fragment]]:
    """Wrap one logical fragment line to exact physical lines <= width.

    Word-aware, breaks long words/paths, repeats the reply spine (and
    bullet hanging indent) on continuation lines, and hard-wraps code
    block lines so their spacing survives.
    """
    width = max(8, int(width))
    if _fragment_width(line) <= width:
        return [list(line)]
    plain = "".join(text for _style, text in line)
    # Continuation prefix: spine (+ marker indent) or leading indent.
    marker = _MARKER.match(plain)
    if plain.startswith("▎"):
        indent = "▎ " + (" " * (len(marker.group(2)) + 1) if marker else "")
        continuation: list[Fragment] = [("class:spine", indent)]
    else:
        leading = len(plain) - len(plain.lstrip(" "))
        continuation = [("class:dim", " " * min(leading, width // 3))] if leading else []
    is_code = any(style == "class:md-codeblock" for style, _text in line)

    atoms: list[Fragment] = []
    for style, text in line:
        if is_code:
            atoms.extend((style, char) for char in text)
        else:
            atoms.extend((style, atom) for atom in _ATOM.findall(text))

    lines: list[list[Fragment]] = []
    current: list[Fragment] = []
    current_width = 0

    def flush() -> None:
        nonlocal current, current_width
        lines.append(_trim_trailing_space(current) if not is_code else current)
        current = list(continuation)
        current_width = _fragment_width(current)

    for style, atom in atoms:
        atom_width = get_cwidth(atom)
        if not is_code and atom.strip() == "":
            # Spaces: keep inside a line, drop at a wrap point / line start
            # (beyond the prefix already present).
            if current_width <= _fragment_width(continuation if lines else []):
                if not lines and current_width + atom_width <= width:
                    current.append((style, atom))
                    current_width += atom_width
                continue
            if current_width + atom_width > width:
                flush()
                continue
            current.append((style, atom))
            current_width += atom_width
            continue
        # Word / code char: split if it alone exceeds the available width.
        while atom:
            available = width - current_width
            if available <= 0:
                flush()
                available = width - current_width
            if get_cwidth(atom) <= available:
                current.append((style, atom))
                current_width += get_cwidth(atom)
                atom = ""
            elif current_width > _fragment_width(continuation if lines else []):
                flush()
            else:
                # Long word/path: fill this line character by character.
                taken = ""
                taken_width = 0
                for char in atom:
                    char_width = get_cwidth(char)
                    if taken_width + char_width > available:
                        break
                    taken += char
                    taken_width += char_width
                if not taken:  # single glyph wider than the line; emit anyway
                    taken = atom[:1]
                    taken_width = get_cwidth(taken)
                current.append((style, taken))
                current_width += taken_width
                atom = atom[len(taken) :]
                if atom:
                    flush()
    if current or not lines:
        lines.append(_trim_trailing_space(current) if not is_code else current)
    return lines


def wrap_fragment_lines(logical_lines: list[list[Fragment]], width: int) -> list[list[Fragment]]:
    """Wrap every logical line; result is the exact physical transcript."""
    physical: list[list[Fragment]] = []
    for line in logical_lines:
        physical.extend(wrap_fragment_line(line, width))
    return physical


class TranscriptControl(FormattedTextControl):
    """FormattedTextControl whose mouse wheel drives ScrollState."""

    def __init__(self, text, on_scroll):
        super().__init__(text, focusable=True, show_cursor=False)
        self._on_scroll = on_scroll

    def mouse_handler(self, mouse_event):
        from prompt_toolkit.mouse_events import MouseEventType

        if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self._on_scroll(3)
            return None
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self._on_scroll(-3)
            return None
        return NotImplemented


class SableCompleter(Completer):
    """Slash-command and @file completion for the chatbox."""

    def __init__(self, workspace: str | Path | None = None):
        self.workspace = Path(workspace) if workspace else None
        self._files: list[str] | None = None

    def _workspace_files(self) -> list[str]:
        if self._files is not None:
            return self._files
        files: list[str] = []
        if self.workspace and self.workspace.is_dir():
            for root, dirs, names in os.walk(self.workspace):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
                for name in names:
                    rel = os.path.relpath(os.path.join(root, name), self.workspace)
                    files.append(rel.replace(os.sep, "/"))
                    if len(files) >= MAX_FILE_COMPLETIONS:
                        break
                if len(files) >= MAX_FILE_COMPLETIONS:
                    break
        self._files = sorted(files)
        return self._files

    def get_completions(self, document, complete_event):
        # Slash commands use the upward suggestion list (slash_suggestions
        # + Float), not prompt_toolkit's completion menu; @file stays here.
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text:
            return
        token = text.rsplit(None, 1)[-1] if text.split() else ""
        if token.startswith("@") and len(token) >= 1:
            prefix = token[1:].lower()
            for path in self._workspace_files():
                if prefix in path.lower():
                    yield Completion(
                        f"@{path}",
                        start_position=-len(token),
                        display=f"@{path}",
                        display_meta="workspace file",
                    )


class TranscriptRenderer(PlainRenderer):
    """PlainRenderer that captures zone lines into the TUI transcript.

    Reuses the classic sectioned rendering verbatim (activity on the error
    stream, reply/report on stdout) and classifies each captured line into
    a transcript style. Redaction happens in PlainRenderer._write path via
    redact_secrets here, matching classic behavior.
    """

    def __init__(self, sink: Callable[[str, str], None], *, verbose: bool = False):
        super().__init__(width=100, verbose=verbose)
        self._sink = sink
        self._zone = "message"
        self.approval_handler: Callable[[CapabilityRequest], ApprovalDecision] | None = None

    @property
    def color_enabled(self) -> bool:
        return True

    def _styled(self, text: str, _style: str) -> str:
        return text

    def begin_task(self) -> None:
        super().begin_task()
        self._zone = "activity"

    def end_task(self) -> None:
        super().end_task()
        if self._zone == "activity":
            self._zone = "message"

    def stream_delta(self, event) -> None:
        text = redact_secrets(str(getattr(event, "text", "") or ""))
        if not text:
            return
        self._streamed_text += text
        self._sink("reply-stream", self._streamed_text)

    def _render_reply(self, reply: str) -> None:
        # Hand the raw Markdown to the TUI; it renders styled fragments.
        # Classic mode keeps the plain wrapped rendering (note in docs).
        self._sink("reply-md", redact_secrets(reply))

    def render_result(self, result, *, verification_enabled=True, mode=None, model=None):
        self._zone = "reply"
        try:
            super().render_result(
                result, verification_enabled=verification_enabled, mode=mode, model=model
            )
        finally:
            self._zone = "message"

    def message(self, message: str = "", *, error: bool = False) -> None:
        previous = self._zone
        if not self._in_task:
            self._zone = "message"
        try:
            super().message(message, error=error)
        finally:
            self._zone = previous

    def render_fields(self, title, rows) -> None:
        previous = self._zone
        self._zone = "message"
        try:
            super().render_fields(title, rows)
        finally:
            self._zone = previous

    def prompt_approval(self, request: CapabilityRequest) -> ApprovalDecision:
        if self.approval_handler is None:
            return ApprovalDecision.DENY
        return self.approval_handler(request)

    def _write(self, text: str = "", *, error: bool = False) -> None:
        clean = ANSI_PATTERN.sub("", redact_secrets(str(text)))
        stripped = clean.strip()
        if stripped in {"· activity", "- activity"}:
            self._sink("activity-header", "· activity")
            return
        if stripped in {"· report", "- report"}:
            self._zone = "report"
            self._sink("report-header", "· report")
            return
        if error:
            style = "activity"
        elif self._zone == "reply" and clean.startswith("▎"):
            style = "reply"
            clean = clean[1:].lstrip()
            self._sink("reply-bar", clean)
            return
        elif self._zone in {"reply", "report", "activity"}:
            style = self._zone
            if self._zone == "reply" and stripped and stripped == stripped.upper():
                # Completed must not look like failure: verified green,
                # unverified/plan amber, red only failure/blocked/cancel.
                if stripped.startswith("COMPLETED"):
                    style = "status-ok" if stripped.endswith("· VERIFIED") else "status-amber"
                elif (
                    stripped.startswith(("FAILED", "BLOCKED", "CANCELLED", "ABORTED"))
                    or "ERROR" in stripped
                ):
                    style = "status-label"
                else:
                    style = "status-amber"
        else:
            style = "message"
        self._sink(style, clean)


class _InputRequest:
    def __init__(self, prompt: str, password: bool = False):
        self.prompt = prompt
        self.password = password
        self.event = threading.Event()
        self.value = ""
        self.error: BaseException | None = None


class SableTui:
    """Full-screen app shell around a classic CLI instance."""

    def __init__(self, cli: Any, *, input=None, output=None, synchronous: bool = False):
        self.cli = cli
        self.synchronous = synchronous
        self.transcript: list[tuple[str, str]] = []
        self.busy = False
        self.busy_label = ""
        self.cancel_event = threading.Event()
        self._cancel_requested = False
        self.exit_code = 0
        self._worker: threading.Thread | None = None
        self.scroll = ScrollState()
        self._transcript_version = 0
        self._wrap_cache: tuple[int, int, list[list[Fragment]]] | None = None
        self._last_wrap_width: int | None = None
        self._last_wrapped_count = 0
        self._activity_start: int | None = None
        self.palette_open = False
        self.palette_index = 0
        self.slash_index = 0
        self._slash_dismissed_text: str | None = None
        self._slash_float: Float | None = None
        self._approval_request: CapabilityRequest | None = None
        self._approval_event = threading.Event()
        self._approval_decision = ApprovalDecision.DENY
        self._input_request: _InputRequest | None = None
        self._started_at = time.monotonic()

        self.renderer = TranscriptRenderer(
            self._append, verbose=bool(getattr(cli, "verbose", False))
        )
        self.renderer.approval_handler = self._request_approval
        cli.renderer = self.renderer
        if getattr(cli, "orchestrator", None) is not None:
            cli.orchestrator.on_status = self.renderer.status
            cli.orchestrator.on_event = self.renderer.on_event
        cli._readline = self._request_line  # adapter: /config etc. prompt via chatbox
        if hasattr(cli, "_refresh_git_branch"):
            try:
                cli._refresh_git_branch()
            except Exception:
                pass

        workspace = None
        executor = getattr(cli, "executor", None)
        if executor is not None:
            workspace = getattr(executor, "current_dir", None) or getattr(
                executor, "project_dir", None
            )
        self.input_buffer = Buffer(
            multiline=True,
            history=InMemoryHistory(),
            completer=SableCompleter(workspace),
            complete_while_typing=True,
            on_text_changed=lambda _b: self._slash_text_changed(),
        )
        self.palette_buffer = Buffer(
            multiline=False, on_text_changed=lambda _b: self._palette_changed()
        )
        self.transcript_window = Window(
            TranscriptControl(self._transcript_fragments, self._scroll_by),
            # Pre-wrapped to exact width and sliced to the viewport by
            # _transcript_fragments; prompt_toolkit must not re-wrap or
            # cursor-clamp the scroll (see ScrollState docstring).
            wrap_lines=False,
            always_hide_cursor=True,
            height=Dimension(weight=1, min=0),
        )
        self.app = Application(
            layout=self._build_layout(),
            key_bindings=self._key_bindings(),
            style=self._style(),
            full_screen=True,
            mouse_support=True,
            refresh_interval=0.25,
            input=input,
            output=output,
        )
        self._append_startup()

    # -- transcript -----------------------------------------------------
    def _terminal_size(self) -> tuple[int, int]:
        """(columns, rows) of the real output; DummyOutput in tests."""
        app = getattr(self, "app", None)
        try:
            size = app.output.get_size() if app is not None else get_app().output.get_size()
            return max(20, int(size.columns)), max(6, int(size.rows))
        except Exception:
            return 80, 24

    def _chatbox_input_rows(self) -> int:
        lines = max(1, self.input_buffer.document.line_count)
        return min(CHATBOX_MAX_INPUT_ROWS, max(CHATBOX_MIN_ROWS - 1, lines))

    def _breathing_row(self, rows: int | None = None) -> bool:
        if rows is None:
            _columns, rows = self._terminal_size()
        return rows >= 30

    def _viewport_rows(self, rows: int | None = None) -> int:
        if rows is None:
            _columns, rows = self._terminal_size()
        # header + divider + status strip + chatbox input + info row
        # + footer (+ breathing row on tall terminals, + palette)
        chrome = 1 + 1 + 1 + self._chatbox_input_rows() + 1 + 1
        if self._breathing_row(rows):
            chrome += 1
        if self.palette_open:
            chrome += 12
        return max(1, rows - chrome)

    def _wrapped_transcript_lines(self, width: int) -> list[list[Fragment]]:
        cache = self._wrap_cache
        if cache is not None and cache[0] == self._transcript_version and cache[1] == width:
            return cache[2]
        lines = wrap_fragment_lines(self._logical_transcript_lines(), width)
        self._wrap_cache = (self._transcript_version, width, lines)
        return lines

    def _sync_scroll(
        self, width: int | None = None, viewport: int | None = None
    ) -> list[list[Fragment]]:
        """Recompute exact physical lines and reconcile the scroll offset.

        On a width change (resize) a scrolled-up offset is scaled by the
        line-count ratio so the view stays near the same content; a
        following view stays glued to the tail.
        """
        columns, rows = self._terminal_size()
        width = max(20, int(width)) if width is not None else columns
        viewport = viewport if viewport is not None else self._viewport_rows(rows)
        lines = self._wrapped_transcript_lines(width)
        if (
            self._last_wrap_width is not None
            and width != self._last_wrap_width
            and not self.scroll.follow
            and self._last_wrapped_count > 0
        ):
            self.scroll.offset = round(self.scroll.offset * len(lines) / self._last_wrapped_count)
            # A resize re-wrap is not new activity.
            self.scroll.content_height = len(lines)
        self._last_wrap_width = width
        self._last_wrapped_count = len(lines)
        self.scroll.on_content(len(lines), viewport)
        return lines

    def _visible_transcript_lines(
        self, width: int | None = None, height: int | None = None
    ) -> list[list[Fragment]]:
        """The exact physical lines currently on screen (scroll proof)."""
        columns, rows = self._terminal_size()
        width = max(20, int(width)) if width is not None else columns
        height = height if height is not None else self._viewport_rows(rows)
        lines = self._sync_scroll(width, height)
        start = self.scroll.offset
        return lines[start : start + max(1, height)]

    def _scroll_by(self, delta: int) -> None:
        self._sync_scroll()
        self.scroll.scroll_by(delta)
        self._invalidate()

    def _scroll_page(self, direction: int) -> None:
        self._sync_scroll()
        self.scroll.page(direction)
        self._invalidate()

    def _scroll_top(self) -> None:
        self._sync_scroll()
        self.scroll.to_top()
        self._invalidate()

    def _scroll_bottom(self) -> None:
        self._sync_scroll()
        self.scroll.to_bottom()
        self._invalidate()

    def _collapse_activity(self) -> None:
        """Replace live activity lines with one dim summary (detail: /details)."""
        start = self._activity_start
        self._activity_start = None
        if start is None or start >= len(self.transcript):
            return
        end = start
        while end < len(self.transcript) and self.transcript[end][0] in {
            "activity-header",
            "activity",
        }:
            end += 1
        block = self.transcript[start:end]
        if not block or block[0][0] != "activity-header":
            return
        context = next((t.strip() for s_, t in block if "context " in t and "files" in t), "")
        tools = sum(1 for s_, t in block if any(sym in t for sym in ("✓", "✗", "◌")))
        bits = [
            b
            for b in (context, f"{tools} tool" + ("s" if tools != 1 else "") if tools else "")
            if b
        ]
        summary = "◇ activity" + (" · " + " · ".join(bits) if bits else "") + " · /details"
        self.transcript[start:end] = [("activity-summary", summary)]

    def _append(self, style: str, text: str) -> None:
        if style == "report-header":
            self._collapse_activity()
        if style == "activity-header":
            self._activity_start = len(self.transcript)
        if style == "reply-stream":
            # Live streamed reply: update the trailing entry in place.
            if self.transcript and self.transcript[-1][0] == "reply-md":
                self.transcript[-1] = ("reply-md", redact_secrets(str(text)))
            else:
                self.transcript.append(("reply-md", redact_secrets(str(text))))
        elif style == "reply-md":
            # Final render of an already-streamed reply replaces it.
            if self.transcript and self.transcript[-1][0] == "reply-md":
                self.transcript[-1] = (style, redact_secrets(str(text)))
            else:
                self.transcript.append((style, redact_secrets(str(text))))
        else:
            for line in str(text).splitlines() or [""]:
                self.transcript.append((style, redact_secrets(line)))
        if len(self.transcript) > MAX_TRANSCRIPT_LINES:
            del self.transcript[: len(self.transcript) - MAX_TRANSCRIPT_LINES]
        self._transcript_version += 1
        self._sync_scroll()
        self._invalidate()

    def _invalidate(self) -> None:
        app = getattr(self, "app", None)
        if app is not None:
            try:
                app.invalidate()
            except Exception:
                pass

    def transcript_text(self) -> str:
        return "\n".join(text for _style, text in self.transcript)

    def _append_startup(self) -> None:
        # Compact welcome under the single ◆ SABLE header: facts + hints,
        # no repeated branding, no tagline.
        cli = self.cli
        workspace = ""
        if getattr(cli, "executor", None) is not None:
            workspace = str(getattr(cli.executor, "current_dir", "") or "")
        provider = cli._provider_label() if hasattr(cli, "_provider_label") else ""
        model = str(cli.cfg.get("main_model", "unknown")) if getattr(cli, "cfg", None) else ""
        if workspace:
            self._append("message", f"  {workspace}")
        facts = [x for x in (provider, model) if x]
        facts.append(
            f"{MODE_LABELS.get(cli.mode, cli.mode)} · verification "
            f"{cli.verification_scope if cli.verify_enabled else 'off'}"
        )
        self._append("activity", "  " + " · ".join(facts))
        self._append("activity", "  /help · shift+tab mode · ctrl+p commands · PgUp/PgDn scroll")
        self._append("message", "")

    def _logical_transcript_lines(self) -> list[list[Fragment]]:
        """Styled logical lines (unwrapped) for the whole transcript."""
        fragments: list[Fragment] = []
        for style, text in self.transcript:
            if style == "user":
                fragments.append(("class:amber", "◆ "))
                fragments.append(("class:user", "you  " + text + "\n"))
            elif style == "reply-md":
                fragments.extend(markdown_fragments(text))
            elif style == "reply-bar":
                fragments.append(("class:spine", "▎ "))
                fragments.append(("class:reply", text + "\n"))
            elif style == "activity-summary":
                fragments.append(("class:dim", text + "\n"))
            elif style in {"activity", "activity-header", "report", "report-header"}:
                fragments.append(("class:dim", text + "\n"))
            elif style in {"status-label", "status-amber", "status-ok"}:
                fragments.append((f"class:{style}", text + "\n"))
            elif style == "reply":
                fragments.append(("class:reply", text + "\n"))
            else:
                fragments.append(("class:message", text + "\n"))
        lines: list[list[Fragment]] = [[]]
        for style, text in fragments:
            parts = text.split("\n")
            for index, part in enumerate(parts):
                if index:
                    lines.append([])
                if part:
                    lines[-1].append((style, part))
        if lines and not lines[-1]:
            lines.pop()
        return lines

    def _transcript_fragments(self):
        """Only the visible slice, pre-wrapped to the terminal width."""
        out: list[Fragment] = []
        for line in self._visible_transcript_lines():
            out.extend(line)
            out.append(("", "\n"))
        return out

    @staticmethod
    def _right_aligned(left, right_parts, width):
        """Pad left fragments so right_parts sit at the right edge.

        right_parts are (style, text) in priority order; lower-priority
        parts drop first on narrow terminals. Never overflows width.
        """
        left_width = sum(get_cwidth(text) for _style, text in left)
        parts = list(right_parts)
        while parts:
            right_text = " · ".join(text for _style, text in parts)
            if left_width + 2 + get_cwidth(right_text) + 1 <= width:
                break
            parts.pop()
        if not parts:
            return left
        right_text = " · ".join(text for _style, text in parts)
        pad = max(2, width - left_width - get_cwidth(right_text) - 1)
        out = list(left)
        out.append(("", " " * pad))
        for index, (style, text) in enumerate(parts):
            if index:
                out.append(("class:dim", " · "))
            out.append((style, text))
        out.append(("", " "))
        return out

    def _divider_fragments(self):
        columns, _rows = self._terminal_size()
        return [("class:divider", "─" * max(1, columns))]

    def _status_strip_fragments(self):
        """Status rail above the chatbox: mode/model left, details right."""
        cli = self.cli
        executor = getattr(cli, "executor", None)
        model = str(cli.cfg.get("main_model", "unknown")) if getattr(cli, "cfg", None) else "—"
        verify = cli.verification_scope if cli.verify_enabled else "off"
        if self._input_request is not None:
            label = self._input_request.prompt.strip() or "input"
            return [("class:amber", "▎ "), ("class:message", label)]
        columns, _rows = self._terminal_size()
        left = [
            ("class:amber", "▎ "),
            (f"class:mode-{cli.mode}", MODE_LABELS.get(cli.mode, str(cli.mode))),
            (
                "class:dim",
                f" · {model} · verify {verify}" if columns >= 100 else f" · {model}",
            ),
        ]
        right: list[tuple[str, str]] = []
        if self.busy:
            frame = SPINNER[int((time.monotonic() - self._started_at) * 8) % len(SPINNER)]
            label = "cancelling…" if self._cancel_requested else (self.busy_label or "working…")
            right.append(("class:amber", f"{frame} {label} · ctrl+c cancel"))
        coverage = (
            getattr(getattr(cli, "last_result", None), "get", lambda *_: None)("coverage")
            if isinstance(getattr(cli, "last_result", None), dict)
            else None
        )
        if isinstance(coverage, dict) and coverage.get("total_files"):
            right.append(
                (
                    "class:dim",
                    f"covered {coverage.get('covered_count', 0)}/{coverage['total_files']} files",
                )
            )
        # Honest scopes: session = this launch (delta from launch
        # baseline), all-time = usage.jsonl. The persisted session record
        # resumes across launches and must never be labeled "session".
        if hasattr(cli, "session_usage"):
            try:
                session_total = int(cli.session_usage().total_tokens)
                right.append(("class:dim", f"session {session_total:,} tok"))
            except Exception:
                pass
        if hasattr(cli, "all_time_usage"):
            try:
                all_time_total = int(cli.all_time_usage().total_tokens)
                if all_time_total:
                    right.append(("class:dim", f"all-time {all_time_total:,} tok"))
            except Exception:
                pass
        if executor is not None and executor.transactions.last is not None:
            right.append(("class:dim", "↶ undo"))
        return self._right_aligned(left, right, columns)

    def _info_row_fragments(self):
        """Info row below the input: workspace/branch left, provider right."""
        cli = self.cli
        executor = getattr(cli, "executor", None)
        workspace = ""
        if executor is not None:
            workspace = str(
                getattr(executor, "current_dir", None) or getattr(executor, "project_dir", "") or ""
            )
        if not workspace:
            workspace = str(getattr(cli, "current_project", "") or "")
        branch = getattr(cli, "display_branch", None)
        left_text = " " + workspace + (f" · {branch}" if branch else "")
        provider = ""
        if hasattr(cli, "_provider_label"):
            try:
                provider = str(cli._provider_label())
            except Exception:
                provider = ""
        model = str(cli.cfg.get("main_model", "")) if getattr(cli, "cfg", None) else ""
        right_text = " · ".join(part for part in (provider, model) if part)
        columns, _rows = self._terminal_size()
        left = [("class:dim", left_text[: max(10, columns // 2)])]
        right = [("class:dim", right_text)] if right_text else []
        return self._right_aligned(left, right, columns)

    def _header_fragments(self):
        cli = self.cli
        branch = getattr(cli, "display_branch", None)
        suffix = f" · {branch}" if branch else ""
        return [
            ("class:amber", " ◆ "),
            ("class:startup", "SABLE "),
            ("class:dim", f"{cli.current_project}{suffix}"),
        ]

    def _mode_line_fragments(self):
        return self._status_strip_fragments()

    def _footer_fragments(self):
        if self._approval_request is not None:
            text = " a allow once · s allow session · d/esc deny"
        elif self.palette_open:
            text = " ↑↓ select · enter run · esc close"
        elif self._slash_visible():
            text = " ↑↓ select · tab/enter complete · esc dismiss"
        elif self.scroll.new_activity:
            text = " ↓ new activity — End to jump · PgUp/PgDn scroll"
        elif self.busy:
            text = " ctrl+c cancel · alt+enter newline"
        else:
            text = " shift+tab mode · ctrl+p commands · ctrl+c exit · alt+enter newline"
        return [("class:dim", text)]

    def _style(self) -> Style:
        # Neutral greys throughout (no warm/amber cast in dim text,
        # borders, code, activity/report, footer, or status strip);
        # amber is only the ◆ mark, accent bar, spinner, heading marker.
        return Style.from_dict(
            {
                "amber": AMBER,
                "startup": f"bold {NEUTRAL_WHITE}",
                "spine": SPINE,
                "dim": DIM_GREY,
                "message": NEUTRAL_WHITE,
                "user": f"bold {NEUTRAL_WHITE}",
                "reply": NEUTRAL_WHITE,
                "status-label": "bold #ff5a5a",
                "status-amber": f"bold {AMBER}",
                "status-ok": "bold #7ac74f",
                "mode-build": f"bold {MODE_COLORS['build']}",
                "mode-plan": f"bold {MODE_COLORS['plan']}",
                "mode-yolo": f"bold {MODE_COLORS['yolo']}",
                "md-heading": f"bold {NEUTRAL_WHITE}",
                "md-bold": f"bold {NEUTRAL_WHITE}",
                "md-italic": f"italic {NEUTRAL_WHITE}",
                "md-strike": f"strike {DIM_GREY}",
                "md-code": "#ececec bg:#333333",
                "md-codeblock": "#d8d8d8 bg:#262626",
                "md-link": "underline #d0d0d0",
                "md-quote": "italic #b8b8b8",
                "md-dim": DIM_GREY,
                "header": f"bg:{PANEL}",
                "palette": "bg:#262626",
                "chatbox": f"bg:{CHATBOX_BG}",
                "divider": DIVIDER_GREY,
                "info": f"bg:{PANEL}",
                "footer": f"bg:{PANEL}",
                "palette-selected": "bold #ffffff bg:#444444",
                "button": "bg:#333333 #e8e8e8",
                "button.focused": "bold #ffffff bg:#444444",
                "frame.border": "#666666",
                "completion-menu": "bg:#222222 #e8e8e8",
                "completion-menu.completion.current": "bg:#444444 #ffffff",
            }
        )

    def _palette_fragments(self):
        matches = fuzzy_filter(self.palette_buffer.text)
        self.palette_index = max(0, min(self.palette_index, len(matches) - 1)) if matches else 0
        fragments: list[tuple[str, str]] = [("class:amber", "▎ commands\n")]
        for index, (_name, usage, description, _needs) in enumerate(matches[:10]):
            style = "class:palette-selected" if index == self.palette_index else "class:message"
            fragments.append((style, f"  {usage:<28} {description}\n"))
        if not matches:
            fragments.append(("class:dim", "  no matching command\n"))
        return fragments

    # -- slash suggestions (upward list above the chatbox) --------------
    def _slash_text_changed(self) -> None:
        self.slash_index = 0
        if self.input_buffer.text != self._slash_dismissed_text:
            self._slash_dismissed_text = None
        self._invalidate()

    def _slash_matches(self) -> list[tuple]:
        if (
            self.palette_open
            or self._approval_request is not None
            or self._input_request is not None
        ):
            return []
        text = self.input_buffer.text
        if text == self._slash_dismissed_text:
            return []
        return slash_suggestions(text)

    def _slash_visible(self) -> bool:
        return bool(self._slash_matches())

    def _slash_move(self, delta: int) -> None:
        matches = self._slash_matches()
        self.slash_index = slash_move(self.slash_index, delta, len(matches))
        self._invalidate()

    def _slash_dismiss(self) -> None:
        self._slash_dismissed_text = self.input_buffer.text
        self._invalidate()

    def _slash_accept(self) -> bool:
        """Complete the selected command into the chatbox. True if done."""
        matches = self._slash_matches()
        if not matches:
            return False
        index = max(0, min(self.slash_index, len(matches) - 1))
        name, _usage, _desc, needs_arg = matches[index]
        text = f"/{name} " if needs_arg else f"/{name}"
        self._slash_dismissed_text = text
        self.input_buffer.text = text
        self.input_buffer.cursor_position = len(text)
        self.slash_index = 0
        self._invalidate()
        return True

    def _slash_fragments(self):
        matches = self._slash_matches()
        columns, _rows = self._terminal_size()
        width = max(20, columns)
        self.slash_index = max(0, min(self.slash_index, len(matches) - 1)) if matches else 0
        fragments: list[tuple[str, str]] = []
        for index, (_name, usage, description, _needs) in enumerate(matches):
            style = "class:palette-selected" if index == self.slash_index else "class:message"
            line = f"  {usage:<24} {description}"
            if get_cwidth(line) > width:
                line = line[: max(0, width - 1)].rstrip() + "…"
            fragments.append((style, line.ljust(width)[:width] + "\n"))
        return fragments or [("", "")]

    def _slash_float_height(self) -> int:
        # Float sits above the divider/chatbox zone; keep its bottom
        # offset in sync with the (variable) chatbox height so the list
        # opens upwards without moving the chatbox, divider, or scroll.
        matches = self._slash_matches()
        if self._slash_float is not None:
            chrome_below = (
                self._chatbox_input_rows()
                + 1  # status strip
                + 1  # divider
                + 1  # info row
                + 1  # footer
                + (1 if self._breathing_row() else 0)
            )
            self._slash_float.bottom = chrome_below
        return max(1, len(matches))

    def _approval_fragments(self):
        request = self._approval_request
        if request is None:
            return [("", "")]
        lines = [
            ("class:status-label", "Elevated capability requested\n\n"),
            ("class:dim", "Capability  "),
            ("class:message", f"{request.capability.value}\n"),
            ("class:dim", "Action      "),
            ("class:message", f"{redact_secrets(request.action)}\n"),
            ("class:dim", "Risk        "),
            ("class:message", f"{str(request.risk).upper()}\n"),
            ("class:dim", "Tool        "),
            ("class:message", f"{request.tool}\n"),
        ]
        if request.reason:
            lines.append(("class:dim", "Reason      "))
            lines.append(("class:message", f"{redact_secrets(request.reason)}\n"))
        lines.append(("class:dim", "\nDefault is deny. Esc / Ctrl+C denies."))
        return lines

    def _chatbox_height(self) -> Dimension:
        # Exact, never squeezed: status strip (1, separate window) + at
        # least 3 input rows, growing to the cap with multiline input.
        # The transcript (weight=1, min=0) absorbs all size changes, so
        # the grey chatbox can never overlap or be overlapped.
        return Dimension.exact(self._chatbox_input_rows())

    def _build_layout(self) -> Layout:
        palette = ConditionalContainer(
            HSplit(
                [
                    Window(
                        BufferControl(buffer=self.palette_buffer),
                        height=Dimension.exact(1),
                        style="class:chatbox",
                        get_line_prefix=lambda *_a: [("class:amber", "▎ /")],
                    ),
                    Window(
                        FormattedTextControl(self._palette_fragments),
                        height=Dimension.exact(11),
                        style="class:palette",
                    ),
                ]
            ),
            filter=Condition(lambda: self.palette_open),
        )
        approval = Float(
            ConditionalContainer(
                Frame(
                    HSplit(
                        [
                            Window(
                                FormattedTextControl(self._approval_fragments),
                                wrap_lines=True,
                                height=Dimension(min=8, max=16),
                            ),
                            VSplit(
                                [
                                    Button(
                                        "Allow once [a]",
                                        handler=lambda: self._decide_approval(
                                            ApprovalDecision.ALLOW_ONCE
                                        ),
                                        width=18,
                                    ),
                                    Button(
                                        "Allow session [s]",
                                        handler=lambda: self._decide_approval(
                                            ApprovalDecision.ALLOW_SESSION
                                        ),
                                        width=20,
                                    ),
                                    Button(
                                        "Deny [d]",
                                        handler=lambda: self._decide_approval(
                                            ApprovalDecision.DENY
                                        ),
                                        width=14,
                                    ),
                                ],
                                padding=1,
                            ),
                        ]
                    ),
                    title="Approval required",
                ),
                filter=Condition(lambda: self._approval_request is not None),
            ),
        )
        self.chatbox_window = Window(
            BufferControl(
                buffer=self.input_buffer,
                focus_on_click=True,
                input_processors=[
                    ConditionalProcessor(
                        PasswordProcessor(),
                        Condition(
                            lambda: bool(self._input_request and self._input_request.password)
                        ),
                    )
                ],
            ),
            height=self._chatbox_height,
            style="class:chatbox",
            wrap_lines=True,
            get_line_prefix=lambda *_a: [("class:amber", "▎ ")],
        )
        body = HSplit(
            [
                Window(
                    FormattedTextControl(self._header_fragments),
                    height=Dimension.exact(1),
                    style="class:header",
                ),
                self.transcript_window,
                palette,
                Window(
                    FormattedTextControl(self._divider_fragments),
                    height=Dimension.exact(1),
                ),
                Window(
                    FormattedTextControl(self._status_strip_fragments),
                    height=Dimension.exact(1),
                    style="class:chatbox",
                ),
                self.chatbox_window,
                ConditionalContainer(
                    Window(height=Dimension.exact(1), style="class:info"),
                    filter=Condition(lambda: self._breathing_row()),
                ),
                Window(
                    FormattedTextControl(self._info_row_fragments),
                    height=Dimension.exact(1),
                    style="class:info",
                ),
                Window(
                    FormattedTextControl(self._footer_fragments),
                    height=Dimension.exact(1),
                    style="class:footer",
                ),
            ]
        )
        slash_float = Float(
            ConditionalContainer(
                Window(
                    FormattedTextControl(self._slash_fragments),
                    style="class:palette",
                ),
                filter=Condition(lambda: self._slash_visible()),
            ),
            left=0,
            bottom=8,
            width=lambda: self._terminal_size()[0],
            height=self._slash_float_height,
            z_index=2,
        )
        self._slash_float = slash_float
        root = FloatContainer(body, floats=[slash_float, approval])
        return Layout(root, focused_element=self.input_buffer)

    def _palette_changed(self) -> None:
        self.palette_index = 0
        self._invalidate()

    # -- actions ----------------------------------------------------------
    def _exit(self, code: int = 0) -> None:
        self.exit_code = code
        if self._approval_request is not None:
            self._decide_approval(ApprovalDecision.DENY)
        if self._input_request is not None:
            self._finish_input_request(error=KeyboardInterrupt())
        try:
            self.app.exit(result=code)
        except Exception:
            pass

    def _toggle_mode(self) -> None:
        if self.busy:
            return
        old_mode = self.cli.mode
        self.cli.mode = cycle_mode(self.cli.mode)
        orchestrator = getattr(self.cli, "orchestrator", None)
        if orchestrator is not None and hasattr(
            getattr(orchestrator, "main", None), "note_mode_change"
        ):
            orchestrator.main.note_mode_change(old_mode, self.cli.mode)
        self._append("activity", f"  mode {self.cli.mode}")
        self._invalidate()

    def _open_palette(self) -> None:
        if self.busy or self._approval_request is not None:
            return
        self.palette_open = True
        self.palette_buffer.reset()
        self.palette_index = 0
        self.app.layout.focus(self.palette_buffer)
        self._invalidate()

    def _close_palette(self) -> None:
        self.palette_open = False
        self.app.layout.focus(self.input_buffer)
        self._invalidate()

    def _palette_move(self, delta: int) -> None:
        matches = fuzzy_filter(self.palette_buffer.text)
        if matches:
            self.palette_index = (self.palette_index + delta) % len(matches)
        self._invalidate()

    def _palette_accept(self) -> None:
        matches = fuzzy_filter(self.palette_buffer.text)
        if not matches:
            self._close_palette()
            return
        name, _usage, _desc, needs_arg = matches[self.palette_index]
        self._close_palette()
        if needs_arg:
            self.input_buffer.text = f"/{name} "
            self.input_buffer.cursor_position = len(self.input_buffer.text)
        else:
            self.submit_text(f"/{name}")

    def _decide_approval(self, decision: ApprovalDecision) -> None:
        if self._approval_request is None:
            return
        self._approval_decision = decision
        self._approval_request = None
        self._approval_event.set()
        self.app.layout.focus(self.input_buffer)
        self._invalidate()

    def _request_approval(self, request: CapabilityRequest) -> ApprovalDecision:
        """Worker-thread side: show modal, block until decision. Deny default."""
        self._approval_decision = ApprovalDecision.DENY
        self._approval_event.clear()
        self._approval_request = request
        self._invalidate()
        self._approval_event.wait()
        return self._approval_decision

    def _request_line(self, prompt: str = "") -> str:
        return self._request_input(prompt, password=False)

    def _request_input(self, prompt: str, *, password: bool) -> str:
        if self.synchronous and not self.busy:
            raise EOFError
        request = _InputRequest(prompt, password=password)
        self._input_request = request
        self._invalidate()
        request.event.wait()
        self._input_request = None
        self._invalidate()
        if request.error is not None:
            raise request.error
        return request.value

    def _finish_input_request(self, value: str = "", error: BaseException | None = None) -> None:
        request = self._input_request
        if request is None:
            return
        request.value = value
        request.error = error
        request.event.set()

    def _ctrl_c(self) -> None:
        if self._approval_request is not None:
            self._decide_approval(ApprovalDecision.DENY)
            return
        if self.palette_open:
            self._close_palette()
            return
        if self._input_request is not None:
            self._finish_input_request(error=KeyboardInterrupt())
            return
        if self.busy:
            if self._cancel_requested:
                # Second Ctrl+C: force exit. Worker is a daemon thread; its
                # result is discarded. Honest escape hatch, not fake cancel.
                self._append("activity", "  force exit — background task result discarded")
                self._exit(130)
                return
            self._cancel_requested = True
            self.cancel_event.set()
            self._append(
                "activity",
                "  cancelling… aborting the in-flight model request; ctrl+c again to force exit",
            )
            self._invalidate()
            return
        self._exit(0)

    def submit_text(self, text: str) -> None:
        text = text.strip("\n")
        if self._input_request is not None:
            self._finish_input_request(value=text.strip())
            return
        if not text.strip() or self.busy:
            return
        self.scroll.follow = True
        self.scroll.new_activity = False
        self._append("user", text.strip())
        self.busy = True
        self.busy_label = "working…"
        self._cancel_requested = False
        self.cancel_event = threading.Event()
        if self.synchronous:
            self._work(text.strip())
        else:
            self._worker = threading.Thread(
                target=self._work, args=(text.strip(),), daemon=True, name="sable-tui-worker"
            )
            self._worker.start()
        self._invalidate()

    def _work(self, text: str) -> None:
        cli = self.cli
        try:
            if text.startswith("/"):
                keep_going = cli._dispatch_command(text)
                if not keep_going:
                    self._append("message", "Bye!")
                    self._exit(0)
                return
            if hasattr(cli, "_ensure_key") and not cli._ensure_key():
                self._append(
                    "message", f"Cannot proceed without a {cli._provider_label()} API key."
                )
                return
            if getattr(cli, "orchestrator", None) is None and hasattr(cli, "_rebuild_agents"):
                cli._rebuild_agents()
                if cli.orchestrator is not None:
                    cli.orchestrator.on_status = self.renderer.status
                    cli.orchestrator.on_event = self.renderer.on_event
            if getattr(cli, "orchestrator", None) is None:
                self._append("message", "The configured provider could not be initialized.")
                return
            self.renderer.begin_task()
            result = cli.orchestrator.handle(
                text,
                mode=cli.mode,
                verify_enabled=cli.verify_enabled,
                run_command=getattr(cli, "run_command", None),
                verification_scope=cli.verification_scope,
                cancel_event=self.cancel_event,
                on_delta=self.renderer.stream_delta,
            )
            cli._print_result(result)
        except KeyboardInterrupt:
            self.renderer.end_task()
            self._append("activity", "  cancelled. Session is still alive.")
        except Exception as exc:  # surface, never crash the shell
            self.renderer.end_task()
            self._append("message", f"Error: {redact_secrets(str(exc))}")
        finally:
            self.busy = False
            self.busy_label = ""
            self._invalidate()

    def _key_bindings(self) -> KeyBindings:
        kb = KeyBindings()
        input_focus = has_focus(self.input_buffer)
        palette_focus = has_focus(self.palette_buffer)
        approval = Condition(lambda: self._approval_request is not None)

        @kb.add("enter", filter=input_focus)
        def _submit(event):
            matches = self._slash_matches()
            if matches:
                index = max(0, min(self.slash_index, len(matches) - 1))
                # Enter completes a partial command; an exact command
                # submits as typed.
                if matches[index][0] != self.input_buffer.text[1:].lower():
                    self._slash_accept()
                    return
            if self.input_buffer.complete_state is not None:
                completion = self.input_buffer.complete_state.current_completion
                if completion is not None:
                    self.input_buffer.apply_completion(completion)
                    return
            text = self.input_buffer.text
            self.input_buffer.reset()
            if text.strip():
                self.input_buffer.history.append_string(text)
            self.submit_text(text)

        @kb.add("escape", "enter", filter=input_focus)
        @kb.add("c-j", filter=input_focus)
        def _newline(event):
            self.input_buffer.insert_text("\n")

        @kb.add("up", filter=input_focus)
        def _history_up(event):
            if self._slash_visible():
                self._slash_move(-1)
            elif self.input_buffer.document.cursor_position_row == 0:
                self.input_buffer.history_backward()
            else:
                event.app.current_buffer.auto_up()

        @kb.add("down", filter=input_focus)
        def _history_down(event):
            if self._slash_visible():
                self._slash_move(1)
                return
            doc = self.input_buffer.document
            if doc.cursor_position_row >= doc.line_count - 1:
                self.input_buffer.history_forward()
            else:
                event.app.current_buffer.auto_down()

        @kb.add("tab", filter=input_focus & Condition(lambda: self._slash_visible()))
        def _slash_tab(event):
            self._slash_accept()

        @kb.add("escape", filter=input_focus & Condition(lambda: self._slash_visible()))
        def _slash_esc(event):
            self._slash_dismiss()

        @kb.add("s-tab")
        def _mode(event):
            self._toggle_mode()

        @kb.add("c-p")
        def _palette(event):
            if self.palette_open:
                self._close_palette()
            else:
                self._open_palette()

        @kb.add("up", filter=palette_focus)
        def _palette_up(event):
            self._palette_move(-1)

        @kb.add("down", filter=palette_focus)
        def _palette_down(event):
            self._palette_move(1)

        @kb.add("enter", filter=palette_focus)
        def _palette_enter(event):
            self._palette_accept()

        @kb.add("escape", filter=palette_focus)
        def _palette_esc(event):
            self._close_palette()

        @kb.add("pageup")
        def _scroll_up(event):
            self._scroll_page(-1)

        @kb.add("pagedown")
        def _scroll_down(event):
            self._scroll_page(1)

        @kb.add("c-home")
        def _scroll_home(event):
            self._scroll_top()

        @kb.add("c-end")
        def _scroll_end(event):
            self._scroll_bottom()

        @kb.add("home", filter=Condition(lambda: not self.input_buffer.text))
        def _home_empty(event):
            self._scroll_top()

        @kb.add(
            "end", filter=Condition(lambda: self.scroll.new_activity or not self.input_buffer.text)
        )
        def _end_jump(event):
            self._scroll_bottom()

        @kb.add("a", filter=approval)
        def _allow_once(event):
            self._decide_approval(ApprovalDecision.ALLOW_ONCE)

        @kb.add("s", filter=approval)
        def _allow_session(event):
            self._decide_approval(ApprovalDecision.ALLOW_SESSION)

        @kb.add("d", filter=approval)
        @kb.add("escape", filter=approval)
        def _deny(event):
            self._decide_approval(ApprovalDecision.DENY)

        @kb.add("c-c")
        def _cancel(event):
            self._ctrl_c()

        @kb.add("c-q")
        @kb.add("c-d", filter=input_focus)
        def _quit(event):
            if self._approval_request is not None:
                self._decide_approval(ApprovalDecision.DENY)
            self._exit(0)

        return kb

    def run(self) -> int:
        original_getpass = cli_settings.getpass
        cli_settings.getpass = lambda prompt="": self._request_input(str(prompt), password=True)
        try:
            result = self.app.run()
        except KeyboardInterrupt:
            return 130
        finally:
            cli_settings.getpass = original_getpass
            if self._approval_request is not None:
                self._decide_approval(ApprovalDecision.DENY)
        if isinstance(result, int):
            return result
        return self.exit_code


def run_tui(cli: Any) -> int:
    return SableTui(cli).run()


__all__ = [
    "CHATBOX_BG",
    "CHATBOX_MIN_ROWS",
    "SableCompleter",
    "ScrollState",
    "SableTui",
    "TranscriptRenderer",
    "approval_decision_for_key",
    "cycle_mode",
    "fuzzy_filter",
    "run_tui",
    "wrap_fragment_line",
    "wrap_fragment_lines",
]
