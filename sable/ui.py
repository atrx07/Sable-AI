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

BANNER = f"""{ACCENT}{B}
    ╔══════════════════════════════════════════════╗
    ║                  S A B L E                   ║
    ╚══════════════════════════════════════════════╝{R}
{DIM}  Bounded coding agent · Termux-first · v2.0 · by atrx07{R}
"""

HELP_TEXT = f"""
{B}{ACCENT}Agent:{R}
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
