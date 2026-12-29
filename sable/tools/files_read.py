"""Read-only filesystem and search tools."""

from __future__ import annotations

import csv
import glob
import json
import os
from pathlib import Path

from ..config import is_blocked_path, redact_secrets
from .base import ToolResult


class ReadFileMixin:
    def read_file(self, path: str) -> ToolResult:
        target, denied = self._safe_path(path, "read_file")
        if denied:
            return denied
        assert target is not None
        try:
            if not target.is_file():
                return ToolResult("read_file", False, error=f"File not found: {path}")
            content = redact_secrets(target.read_text(errors="replace"))
            content, truncated = self._trim(content)
            return ToolResult(
                "read_file",
                True,
                output=f"── {self._rel(target)} ──\n{content}",
                truncated=truncated,
            )
        except OSError as exc:
            return ToolResult("read_file", False, error=str(exc))

    def read_file_lines(self, path: str, start: int = 1, end: int | None = None) -> ToolResult:
        target, denied = self._safe_path(path, "read_file_lines")
        if denied:
            return denied
        assert target is not None
        try:
            lines = target.read_text(errors="replace").splitlines(keepends=True)
            start = max(1, int(start))
            end = min(len(lines), int(end or len(lines)))
            selected = "".join(f"{idx:4d} │ {lines[idx - 1]}" for idx in range(start, end + 1))
            selected, truncated = self._trim(selected)
            return ToolResult(
                "read_file_lines",
                True,
                output=f"Lines {start}-{end} of {len(lines)}:\n{selected}",
                truncated=truncated,
            )
        except OSError as exc:
            return ToolResult("read_file_lines", False, error=str(exc))

    def list_files(self, path: str = ".") -> ToolResult:
        target, denied = self._safe_path(path, "list_files")
        if denied:
            return denied
        assert target is not None
        if not target.exists():
            return ToolResult("list_files", False, error=f"Not found: {path}")
        lines: list[str] = []
        count = 0
        try:
            for root, dirs, files in os.walk(target):
                dirs[:] = [
                    d
                    for d in sorted(dirs)
                    if d not in {".git", ".sable", "node_modules", "__pycache__", "venv", ".venv"}
                ]
                root_path = Path(root)
                level = len(root_path.relative_to(target).parts)
                lines.append(f"{'  ' * level}📁 {root_path.name}/")
                for name in sorted(files):
                    if is_blocked_path(name):
                        continue
                    p = root_path / name
                    try:
                        size = p.stat().st_size
                    except OSError:
                        size = 0
                    lines.append(f"{'  ' * (level + 1)}📄 {name} ({size}B)")
                    count += 1
                    if count >= 500:
                        lines.append("... [listing capped at 500 files]")
                        return ToolResult(
                            "list_files", True, output="\n".join(lines), truncated=True
                        )
            return ToolResult("list_files", True, output="\n".join(lines))
        except OSError as exc:
            return ToolResult("list_files", False, error=str(exc))

    def search_files(self, pattern: str, path: str = ".") -> ToolResult:
        target, denied = self._safe_path(path, "search_files")
        if denied:
            return denied
        assert target is not None
        try:
            matches = []
            for raw in glob.glob(str(target / "**" / pattern), recursive=True):
                p = Path(raw).resolve(strict=False)
                try:
                    rel = self.workspace.relative(p)
                except ValueError:
                    continue
                if is_blocked_path(rel) or any(
                    part in {".git", ".sable", "node_modules", "venv", ".venv"} for part in p.parts
                ):
                    continue
                matches.append(rel)
                if len(matches) >= 50:
                    break
            output = "\n".join(sorted(set(matches))) or f"No files matching '{pattern}'"
            if len(matches) >= 50:
                output += "\n... [capped at 50 matches; narrow the pattern or path]"
            return ToolResult(
                "search_files",
                True,
                output=output,
                truncated=len(matches) >= 50,
            )
        except (OSError, ValueError) as exc:
            return ToolResult("search_files", False, error=str(exc))

    def grep_files(self, text: str, path: str = ".", ext: str = "") -> ToolResult:
        target, denied = self._safe_path(path, "grep_files")
        if denied:
            return denied
        assert target is not None
        matches: list[str] = []
        try:
            for p in target.rglob("*"):
                if len(matches) >= 50:
                    break
                if not p.is_file() or any(
                    part in {".git", ".sable", "node_modules", "venv", ".venv", "__pycache__"}
                    for part in p.parts
                ):
                    continue
                if ext and p.suffix != ext:
                    continue
                rel = self._rel(p)
                if is_blocked_path(rel):
                    continue
                try:
                    for line_no, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                        if text in line:
                            matches.append(f"{rel}:{line_no}:{redact_secrets(line[:300])}")
                            if len(matches) >= 50:
                                break
                except OSError:
                    continue
            output = "\n".join(matches) or "(no matches)"
            if len(matches) >= 50:
                output += "\n... [capped at 50 matches; narrow the text, path, or ext]"
            return ToolResult(
                "grep_files",
                True,
                output=output,
                truncated=len(matches) >= 50,
            )
        except OSError as exc:
            return ToolResult("grep_files", False, error=str(exc))

    def file_info(self, path: str) -> ToolResult:
        target, denied = self._safe_path(path, "file_info")
        if denied:
            return denied
        assert target is not None
        try:
            stat = target.stat()
            kind = "directory" if target.is_dir() else "file"
            return ToolResult(
                "file_info",
                True,
                output=f"{kind}: {self._rel(target)}\nsize: {stat.st_size} bytes\nmode: {oct(stat.st_mode & 0o777)}",
            )
        except OSError as exc:
            return ToolResult("file_info", False, error=str(exc))

    def disk_usage(self, path: str = ".") -> ToolResult:
        target, denied = self._safe_path(path, "disk_usage")
        if denied:
            return denied
        assert target is not None
        total = 0
        try:
            if target.is_file():
                total = target.stat().st_size
            else:
                for p in target.rglob("*"):
                    if p.is_file() and not any(
                        part in {".git", "node_modules", "venv", ".venv"} for part in p.parts
                    ):
                        try:
                            total += p.stat().st_size
                        except OSError:
                            pass
            return ToolResult(
                "disk_usage", True, output=f"{self._rel(target)}: {total / (1024 * 1024):.2f} MiB"
            )
        except OSError as exc:
            return ToolResult("disk_usage", False, error=str(exc))

    def data_stats(self, path: str, column: str = "") -> ToolResult:
        """CSV/TSV statistics without a scratch script.

        Streams the file (row-capped) and returns structured JSON:
        header, data-row count, and per-column non-empty count,
        first/last value, and numeric count/sum/min/max where the
        column parses as numbers. This is the sanctioned route for
        "header / rows / first+last timestamp / total PnL" questions —
        no helper script is written into the workspace.
        """
        target, denied = self._safe_path(path, "data_stats")
        if denied:
            return denied
        assert target is not None
        if not target.is_file():
            return ToolResult("data_stats", False, error=f"File not found: {path}")
        suffix = target.suffix.lower()
        if suffix not in {".csv", ".tsv"}:
            return ToolResult(
                "data_stats",
                False,
                error=f"data_stats supports .csv/.tsv only, got '{suffix or path}'.",
            )
        delimiter = "\t" if suffix == ".tsv" else ","
        max_rows = 1_000_000
        try:
            with target.open(newline="", errors="replace") as handle:
                reader = csv.reader(handle, delimiter=delimiter)
                header = next(reader, [])
                columns: dict[str, dict] = {
                    name: {
                        "non_empty": 0,
                        "first": None,
                        "last": None,
                        "numeric_count": 0,
                        "sum": 0.0,
                        "min": None,
                        "max": None,
                    }
                    for name in header
                }
                rows = 0
                truncated = False
                for row in reader:
                    if rows >= max_rows:
                        truncated = True
                        break
                    rows += 1
                    for index, name in enumerate(header):
                        value = row[index].strip() if index < len(row) else ""
                        if not value:
                            continue
                        stats = columns[name]
                        stats["non_empty"] += 1
                        if stats["first"] is None:
                            stats["first"] = value[:120]
                        stats["last"] = value[:120]
                        try:
                            number = float(value.replace(",", ""))
                        except ValueError:
                            continue
                        stats["numeric_count"] += 1
                        stats["sum"] += number
                        stats["min"] = number if stats["min"] is None else min(stats["min"], number)
                        stats["max"] = number if stats["max"] is None else max(stats["max"], number)
        except OSError as exc:
            return ToolResult("data_stats", False, error=str(exc))
        wanted = str(column or "").strip()
        if wanted and wanted not in columns:
            return ToolResult(
                "data_stats",
                False,
                error=f"Column '{wanted}' not in header: {', '.join(header)}",
            )
        selected = {wanted: columns[wanted]} if wanted else columns
        for stats in selected.values():
            if not stats["numeric_count"]:
                stats.pop("sum"), stats.pop("min"), stats.pop("max")
            stats["sum"] = round(stats["sum"], 6) if "sum" in stats else None
            if stats["sum"] is None:
                stats.pop("sum")
        payload = {
            "path": self._rel(target),
            "header": header,
            "data_rows": rows,
            "columns": selected,
            "truncated": truncated,
        }
        return ToolResult(
            "data_stats",
            True,
            output=redact_secrets(json.dumps(payload, indent=2)),
            truncated=truncated,
        )
