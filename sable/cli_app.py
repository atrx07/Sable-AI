"""Top-level Sable command application.

This module owns process arguments and exit codes. The interactive ``CLI``
class remains responsible for the established slash-command shell.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Callable, Sequence, TextIO

from .cli import CLI
from .cli_args import (
    ExitCode,
    exit_code_for_result,
    parse_cli_args,
    resolve_workspace,
    version_text,
)
from .doctor import diagnose
from .doctor import render_text as render_doctor_text


def _apply_overrides(cli: CLI, *, mode: str | None, verify: str | None) -> None:
    if mode:
        cli.mode = mode
    if verify == "off":
        cli.verify_enabled = False
    elif verify:
        cli.verify_enabled = True
        cli.verification_scope = verify


def should_use_tui(
    options,
    *,
    stdin_isatty: bool,
    stdout_isatty: bool,
    environ: dict | None = None,
    prompt_toolkit_available: bool | None = None,
) -> bool:
    """TUI only for interactive chat on a real, color-capable terminal."""
    if options.command not in {"legacy", "chat"}:
        return False
    if options.classic or options.plain or options.quiet or options.json_output:
        return False
    if options.no_color or not stdin_isatty or not stdout_isatty:
        return False
    env = os.environ if environ is None else environ
    if "NO_COLOR" in env or env.get("TERM", "").lower() == "dumb":
        return False
    if prompt_toolkit_available is None:
        prompt_toolkit_available = importlib.util.find_spec("prompt_toolkit") is not None
    return bool(prompt_toolkit_available)


def _basic_doctor(workspace: Path, *, stdout: TextIO) -> ExitCode:
    report = diagnose(workspace)
    print(render_doctor_text(report), file=stdout)
    return report.exit_code


def _run_cli(
    argv: Sequence[str] | None = None,
    *,
    cli_factory: Callable[..., CLI] = CLI,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin_isatty: bool | None = None,
) -> int:
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    options = parse_cli_args(list(argv or []))
    if options.json_output and options.command != "run":
        print("sable: --json is supported only with `sable run`.", file=stderr)
        return int(ExitCode.USAGE)
    if options.command == "version":
        print(version_text(), file=stdout)
        return int(ExitCode.SUCCESS)

    # Bare `sable` (legacy, no args) opens the current directory, exactly
    # like `sable .` — never a silent default project. The project slots
    # remain available explicitly through the /project command.
    workspace_value = options.workspace
    if workspace_value is None and options.command == "legacy":
        workspace_value = "."
    try:
        workspace = resolve_workspace(workspace_value) if workspace_value is not None else None
    except ValueError as exc:
        print(f"sable: {exc}", file=stderr)
        return int(ExitCode.USAGE)

    if options.command == "doctor":
        assert workspace is not None
        return int(_basic_doctor(workspace, stdout=stdout))

    interactive_input = sys.stdin.isatty() if stdin_isatty is None else bool(stdin_isatty)
    cli = cli_factory(
        workspace=workspace,
        interactive_approvals=interactive_input,
    )
    configure = getattr(cli, "configure_presentation", None)
    if configure is not None:
        configure(
            plain=bool(options.plain),
            no_color=bool(options.no_color),
            quiet=bool(options.quiet),
            verbose=bool(options.verbose),
            json_output=bool(options.json_output),
            stdout=stdout,
            stderr=stderr,
        )
    else:
        cli.plain = bool(options.plain)
        cli.no_color = bool(options.no_color)
        cli.quiet = bool(options.quiet)
        cli.verbose = bool(options.verbose)
    _apply_overrides(cli, mode=options.mode, verify=options.verify)

    if options.command in {"legacy", "chat"}:
        stdout_isatty = bool(getattr(stdout, "isatty", lambda: False)())
        if should_use_tui(options, stdin_isatty=interactive_input, stdout_isatty=stdout_isatty):
            try:
                from .tui import run_tui

                return int(run_tui(cli))
            except Exception:
                print(
                    "sable: TUI unavailable, falling back to classic shell.",
                    file=stderr,
                )
        cli.run()
        return int(ExitCode.SUCCESS)

    if options.command == "run":
        result = cli.run_once(options.task or "")
        cli._print_result(result)
        return int(exit_code_for_result(result))

    print(f"sable: unsupported command {options.command}", file=stderr)
    return int(ExitCode.USAGE)


def main(argv: Sequence[str] | None = None) -> int:
    return run_cli(sys.argv[1:] if argv is None else argv)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    cli_factory: Callable[..., CLI] = CLI,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    stdin_isatty: bool | None = None,
) -> int:
    """Run Sable; Ctrl+C anywhere exits cleanly with code 130, no traceback."""
    try:
        return _run_cli(
            argv,
            cli_factory=cli_factory,
            stdout=stdout,
            stderr=stderr,
            stdin_isatty=stdin_isatty,
        )
    except KeyboardInterrupt:
        print("Cancelled.", file=stdout or sys.stdout)
        return int(ExitCode.CANCELLED)


__all__ = ["main", "run_cli", "should_use_tui"]
