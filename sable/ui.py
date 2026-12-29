"""Terminal colors, banner, and display helpers."""

from __future__ import annotations

R = "\033[0m"
B = "\033[1m"
DIM = "\033[2m"
CYN = "\033[96m"
GRN = "\033[92m"
YLW = "\033[93m"
RED = "\033[91m"
MGT = "\033[95m"
BLU = "\033[94m"
ACCENT = "\033[38;5;214m"  # Sable amber

# Slash commands as data: (name, usage, description, needs_argument).
# The TUI autocomplete/palette and any future frontend (Node port) consume
# this list; classic HELP_TEXT below remains the human-readable rendering.
SLASH_COMMANDS = (
    ("help", "/help", "Show all commands", False),
    ("status", "/status", "Workspace, Git, mode, backend, session", False),
    ("details", "/details", "Full report for the last task result", False),
    ("diff", "/diff [file]", "Bounded Git diff", False),
    ("usage", "/usage", "Model calls and token usage", False),
    ("cost", "/cost", "Alias for /usage", False),
    ("doctor", "/doctor", "Diagnostics for the active workspace", False),
    ("mode", "/mode plan|build|yolo", "Permission mode", True),
    ("verify", "/verify on|off|scope", "Verification toggle or scope", True),
    ("run", "/run <command>", "Override verification command", True),
    ("undo", "/undo [id] [--dry-run]", "Restore an eligible transaction", False),
    ("txn", "/txn [list|show <id>]", "Retained transactions", False),
    ("session", "/session [list|show <id>]", "Persistent sessions", False),
    ("trace", "/trace [task-id]", "Redacted runtime events", False),
    ("sandbox", "/sandbox", "Backend availability and guarantees", False),
    ("clear", "/clear", "Clear conversation memory", False),
    ("history", "/history", "Recent conversation turns", False),
    ("keys", "/keys", "Manage API credentials", False),
    ("models", "/models", "Fetch live models from the provider", False),
    ("model", "/model [fast] <name>", "Show or switch the active model", False),
    ("provider", "/provider [name]", "Show or switch the active provider", False),
    ("config", "/config", "Show/edit models and provider settings", False),
    ("project", "/project <name>", "Switch/create project", True),
    ("projects", "/projects", "List projects", False),
    ("ls", "/ls [path]", "List workspace files", False),
    ("cat", "/cat <file>", "Read file", True),
    ("mkdir", "/mkdir <dir>", "Create directory", True),
    ("rm", "/rm <path>", "Delete with confirmation", True),
    ("cp", "/cp <src> <dst>", "Copy file/directory", True),
    ("mv", "/mv <src> <dst>", "Move/rename", True),
    ("find", "/find <pattern>", "Glob search", True),
    ("grep", "/grep <text> [ext]", "Text search", True),
    ("info", "/info <path>", "File metadata", True),
    ("df", "/df", "Workspace disk usage", False),
    ("cd", "/cd <path>", "Change cwd inside workspace", True),
    ("pwd", "/pwd", "Show cwd", False),
    ("git", "/git <subcommand>", "Git status/diff/log/branch/add/commit/push/pull", True),
    ("exit", "/exit", "Leave Sable", False),
    ("quit", "/quit", "Leave Sable", False),
)

BANNER = f"""{ACCENT}{B}
    ╔══════════════════════════════════════════════╗
    ║                  S A B L E                   ║
    ╚══════════════════════════════════════════════╝{R}
{DIM}  Bounded coding agent · Termux-first · by atrx07{R}
"""

START_HERE = f"""
{B}{ACCENT}Start here:{R}
  {CYN}/mode plan{R} then ask for a plan · {CYN}/mode build{R} then "do it"
  {CYN}/model <name>{R} switch model · {CYN}/provider <name>{R} switch provider
  {CYN}/diff{R} what changed · {CYN}/undo --dry-run{R} preview rollback · {CYN}/usage{R} tokens
  Examples: "audit the full project", "fix the failing test", "/help diff"
"""

SHORTCUTS = f"""
{B}{ACCENT}Shortcuts (TUI):{R}
  shift+tab mode plan/build · ctrl+p command palette · / autocomplete
  @file mention · alt+enter / ctrl+j newline · up/down history
  PgUp/PgDn + mouse wheel scroll · End jump to latest
  ctrl+c cancel task (aborts in-flight request) · ctrl+q / ctrl+d exit
{B}{ACCENT}Shortcuts (classic):{R}
  ctrl+c cancel task / exit at prompt · up-arrow history (terminal)
"""

HELP_TEXT = f"""
{START_HERE}{B}{ACCENT}Agent:{R}
  {CYN}/status{R}                Show workspace, Git, mode, backend and session state
  {CYN}/details{R}               Full report for the last task result
  {CYN}/exit{R}                  Leave Sable (also /quit, /q; Ctrl+C at the prompt)
  {CYN}/diff [file]{R}           Show the current bounded Git diff
  {CYN}/usage{R}                 Show model calls and token usage; /cost is an alias
  {CYN}/doctor{R}                Run concise diagnostics for the active workspace
  {CYN}/mode plan|build|yolo{R}  Permission mode (default: build)
  {CYN}/verify on|off|scope{R}   Verification toggle or quick/affected/full scope
  {CYN}/run <command>{R}         Override verification command for this session
  {CYN}/undo [id] [--dry-run]{R} Restore an eligible transaction, or preview it
  {CYN}/txn [list]{R}            Show active/latest or retained transactions
  {CYN}/txn show <id>{R}         Inspect one transaction without dumping snapshots
  {CYN}/session [list]{R}        Show the current or retained persistent sessions
  {CYN}/session show <id>{R}     Inspect one session summary
  {CYN}/trace [task-id]{R}       Show redacted runtime events for the current session
  {CYN}/sandbox{R}               Show backend availability and actual guarantees
  {CYN}/clear{R}                 Clear conversation memory
  {CYN}/history{R}               Show recent conversation turns

{B}{ACCENT}Providers:{R}
  {CYN}/keys{R}                  Manage API credentials for the active provider
  {CYN}/keys use <1|2|3>{R}      Choose preferred Groq key slot (Groq only)
  {CYN}/models{R}                Fetch live models from the active provider
  {CYN}/model [fast] <name>{R}   Show or switch model (persisted)
  {CYN}/provider [name]{R}       Show or switch provider (persisted)
  {CYN}/config{R}                Show/edit models and provider settings

{B}{ACCENT}Projects / files:{R}
  {CYN}/project <name>{R}        Switch/create project
  {CYN}/projects{R}              List projects
  {CYN}/ls [path]{R}             List workspace files
  {CYN}/cat <file>{R}            Read file
  {CYN}/mkdir <dir>{R}           Create directory
  {CYN}/rm <path>{R}             Delete with confirmation
  {CYN}/cp <src> <dst>{R}        Copy file/directory
  {CYN}/mv <src> <dst>{R}        Move/rename
  {CYN}/find <pattern>{R}        Glob search
  {CYN}/grep <text> [ext]{R}     Text search
  {CYN}/info <path>{R}           Metadata
  {CYN}/df{R}                    Workspace disk usage
  {CYN}/cd <path>{R}             Change cwd inside workspace jail
  {CYN}/pwd{R}                   Show cwd

{B}{ACCENT}Git:{R}
  {CYN}/git init [url]{R}        Initialize git (main by default)
  {CYN}/git remote <url>{R}      Set origin
  {CYN}/git status{R}            Status
  {CYN}/git diff [file]{R}       Diff
  {CYN}/git log [n]{R}           Log
  {CYN}/git branch [name]{R}     List/switch/create branch
  {CYN}/git add [paths]{R}       Stage paths manually
  {CYN}/git commit <message>{R}  Commit
  {CYN}/git push [branch]{R}     Explicit push using your normal Git auth
  {CYN}/git pull [branch]{R}     Explicit rebase pull
  {CYN}/git clone <url> [dest]{R} Clone
  {CYN}/git stash [pop]{R}       Stash/pop

{SHORTCUTS}
{DIM}/undo restores filesystem state captured by Sable file tools; it does not rewrite Git history
or reverse arbitrary side effects produced by executed project code.{R}

{B}Natural-language requests go through the bounded agent loop.{R}
"""


def _hr(char: str = "─", width: int = 64, color: str = DIM) -> str:
    return f"{color}{char * width}{R}"


def _mask(key: str) -> str:
    if not key:
        return f"{RED}(not set){R}"
    # Slot numbers identify credentials; never expose any credential characters.
    return f"{GRN}(configured){R}"


def render_help(query: str = "") -> str:
    """Full help, or only lines matching a search query."""
    query = str(query or "").strip().lower()
    if not query:
        return HELP_TEXT
    import re as _re

    plain = _re.sub(r"\033\[[0-9;]*m", "", HELP_TEXT)
    hits = [line for line in plain.splitlines() if query in line.lower()]
    # Also match slash-command data so /help model finds /model etc.
    for name, usage, description, _needs in SLASH_COMMANDS:
        if query in name or query in description.lower():
            line = f"  {usage:<28} {description}"
            if line.strip() not in {hit.strip() for hit in hits}:
                hits.append(line)
    if not hits:
        return f"No help matches '{query}'. Try /help for everything."
    return f"Help matches for '{query}':\n" + "\n".join(hits)
