import argparse
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import ClassVar, Literal

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.containers import VerticalScroll
from textual.widgets import Collapsible, Footer, Header, Static

if __package__:
    from ._exiftool import (
        find_exiftool,
        parse_exif_timestamp,
        read_all_timestamps,
    )
    from ._patterns import (
        FilenameMatch,
        FilenamePattern,
        load_patterns_with_source,
        parse_filename_timestamp,
    )
else:
    from _exiftool import (
        find_exiftool,
        parse_exif_timestamp,
        read_all_timestamps,
    )
    from _patterns import (
        FilenameMatch,
        FilenamePattern,
        load_patterns_with_source,
        parse_filename_timestamp,
    )

logger = logging.getLogger(__name__)

BUILTIN_PATTERNS: list[FilenamePattern] = [
    {
        "regex": re.compile(r"^(.*)=_=(\d{4}-\d{2}-\d{2}T\d{6}(?:\.\d{3})?Z).*"),
        "group": 2,
        "formats": ["%Y-%m-%dT%H%M%S.%fZ", "%Y-%m-%dT%H%M%SZ"],
    },
    {
        "regex": re.compile(r"^(.*)__(\d{4}-\d{2}-\d{2}T\d{6}(?:\.\d{3})?Z).*"),
        "group": 2,
        "formats": ["%Y-%m-%dT%H%M%S.%fZ", "%Y-%m-%dT%H%M%SZ"],
    },
    {
        "regex": re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}).*"),
        "group": 1,
        "formats": ["%Y-%m-%d %H.%M.%S"],
    },
    {
        "regex": re.compile(r"^(\d{6})\s+.*"),
        "group": 1,
        "formats": ["%y%m%d"],
    },
    {
        "regex": re.compile(r"^(\d{6})-.*"),
        "group": 1,
        "formats": ["%y%m%d"],
    },
    {
        "regex": re.compile(r"^(\d{6})\..*"),
        "group": 1,
        "formats": ["%y%m%d"],
    },
    {
        "regex": re.compile(r"^(\d{6})_.*"),
        "group": 1,
        "formats": ["%y%m%d"],
    },
]

AuditReason = Literal[
    "pattern_non_compliant",
    "invalid_filename_timestamp",
    "exiftool_error",
    "missing_timestamp",
    "timestamp_mismatch",
    "partial_timestamp_mismatch",
    "compliant",
]

NON_COMPLIANT_REASONS: tuple[tuple[AuditReason, str], ...] = (
    ("pattern_non_compliant", "Pattern non-compliant"),
    ("invalid_filename_timestamp", "Invalid filename date/timestamp"),
    ("missing_timestamp", "Missing embedded timestamp"),
    ("timestamp_mismatch", "Timestamp mismatch (all attributes)"),
    ("partial_timestamp_mismatch", "Partial timestamp mismatch (some attributes)"),
    ("exiftool_error", "ExifTool read error"),
)


@dataclass(frozen=True)
class TagCheck:
    tag: str
    raw_value: str
    normalized: str
    matches: bool


@dataclass(frozen=True)
class FileAudit:
    path: Path
    reason: AuditReason
    filename_match: FilenameMatch
    tag_checks: tuple[TagCheck, ...] = ()
    unparsed_tags: tuple[tuple[str, str], ...] = ()
    error: str | None = None

    @property
    def is_compliant(self) -> bool:
        return self.reason == "compliant"


@dataclass
class AuditReport:
    directories: list[Path]
    executable: str
    pattern_source: str
    items: list[FileAudit] = field(default_factory=list)

    @property
    def total_files(self) -> int:
        return len(self.items)

    def by_reason(self, reason: AuditReason) -> list[FileAudit]:
        return [item for item in self.items if item.reason == reason]

    @property
    def compliant_count(self) -> int:
        return sum(1 for item in self.items if item.is_compliant)

    @property
    def non_compliant_count(self) -> int:
        return sum(1 for item in self.items if not item.is_compliant)


def format_expected(fn_match: FilenameMatch) -> str:
    if fn_match.timestamp is None:
        return "<invalid>"
    if fn_match.precision == "date":
        return f"{fn_match.timestamp.strftime('%Y-%m-%d')} (YYMMDD)"
    return f"{fn_match.timestamp.strftime('%Y-%m-%d %H:%M:%S')} (timestamp)"


def _compare_timestamp(
    expected: datetime,
    precision: Literal["date", "datetime"],
    actual: datetime,
    actual_has_time: bool,
) -> bool:
    if precision == "date" or not actual_has_time:
        return actual.date() == expected.date()
    return actual == expected


def evaluate_file_metadata(
    path: Path,
    fn_match: FilenameMatch,
    raw_tags: dict[str, str],
    exif_error: str | None,
) -> FileAudit:
    assert fn_match.timestamp is not None
    assert fn_match.precision is not None

    tag_checks: list[TagCheck] = []
    unparsed_tags: list[tuple[str, str]] = []

    for tag_name, raw_value in sorted(raw_tags.items()):
        parsed = parse_exif_timestamp(raw_value)
        if parsed is None:
            unparsed_tags.append((tag_name, raw_value))
            continue
        actual_dt, has_time = parsed
        normalized = (
            actual_dt.strftime("%Y-%m-%d %H:%M:%S")
            if has_time
            else actual_dt.strftime("%Y-%m-%d")
        )
        matches = _compare_timestamp(
            fn_match.timestamp, fn_match.precision, actual_dt, has_time
        )
        tag_checks.append(
            TagCheck(
                tag=tag_name,
                raw_value=raw_value,
                normalized=normalized,
                matches=matches,
            )
        )

    if exif_error and not tag_checks:
        return FileAudit(
            path=path,
            reason="exiftool_error",
            filename_match=fn_match,
            unparsed_tags=tuple(unparsed_tags),
            error=exif_error,
        )

    if not tag_checks:
        return FileAudit(
            path=path,
            reason="missing_timestamp",
            filename_match=fn_match,
            unparsed_tags=tuple(unparsed_tags),
        )

    matched_count = sum(1 for check in tag_checks if check.matches)
    if matched_count == len(tag_checks):
        reason: AuditReason = "compliant"
    elif matched_count == 0:
        reason = "timestamp_mismatch"
    else:
        reason = "partial_timestamp_mismatch"

    return FileAudit(
        path=path,
        reason=reason,
        filename_match=fn_match,
        tag_checks=tuple(tag_checks),
        unparsed_tags=tuple(unparsed_tags),
        error=exif_error,
    )


def collect_files(directories: Sequence[Path]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for directory in directories:
        resolved_dir = directory.resolve()
        if not resolved_dir.is_dir():
            raise FileNotFoundError(f"Directory not found: {resolved_dir}")
        for entry in sorted(resolved_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            resolved_file = entry.resolve()
            if resolved_file not in seen:
                seen.add(resolved_file)
                files.append(entry)
    return files


def audit_directories(
    directories: Sequence[Path],
    executable: str,
    patterns: Sequence[FilenamePattern],
    pattern_source: str = "built-in",
) -> AuditReport:
    resolved_dirs = [directory.resolve() for directory in directories]
    files = collect_files(resolved_dirs)

    parsed_matches: list[tuple[Path, FilenameMatch]] = []
    exif_targets: list[Path] = []
    for file_path in files:
        fn_match = parse_filename_timestamp(file_path.name, patterns)
        parsed_matches.append((file_path, fn_match))
        if fn_match.matched and fn_match.timestamp is not None:
            exif_targets.append(file_path)

    metadata_map = read_all_timestamps(executable, exif_targets) if exif_targets else {}

    items: list[FileAudit] = []
    for file_path, fn_match in parsed_matches:
        if not fn_match.matched:
            items.append(
                FileAudit(
                    path=file_path,
                    reason="pattern_non_compliant",
                    filename_match=fn_match,
                )
            )
            continue
        if fn_match.timestamp is None:
            items.append(
                FileAudit(
                    path=file_path,
                    reason="invalid_filename_timestamp",
                    filename_match=fn_match,
                )
            )
            continue

        raw_tags, exif_error = metadata_map.get(
            file_path.resolve(), ({}, "ExifTool returned no data for file")
        )
        items.append(evaluate_file_metadata(file_path, fn_match, raw_tags, exif_error))

    return AuditReport(
        directories=resolved_dirs,
        executable=executable,
        pattern_source=pattern_source,
        items=items,
    )


def format_audit_entry(item: FileAudit, show_parent: bool) -> str:
    display_name = (
        f"{item.path.parent.name}/{item.path.name}" if show_parent else item.path.name
    )
    escaped_name = escape(display_name)

    if item.reason == "pattern_non_compliant":
        return f"[red]{escaped_name}[/red]\n  no matching pattern in pattern.json"

    if item.reason == "invalid_filename_timestamp":
        raw = escape(item.filename_match.raw_value or "")
        pat = escape(item.filename_match.pattern or "")
        return (
            f"[red]{escaped_name}[/red]\n"
            f"  matched pattern: {pat}\n"
            f"  invalid date/timestamp: {raw}"
        )

    expected = escape(format_expected(item.filename_match))
    if item.reason == "exiftool_error":
        err = escape(item.error or "Unknown ExifTool error")
        return (
            f"[red]{escaped_name}[/red]\n"
            f"  expected: {expected}\n"
            f"  exiftool error: {err}"
        )

    if item.reason == "missing_timestamp":
        lines = [
            f"[yellow]{escaped_name}[/yellow]",
            f"  expected: {expected}",
            "  no valid embedded timestamp attributes found",
        ]
        if item.unparsed_tags:
            ignored = ", ".join(
                f"{escape(tag)}={escape(val)}" for tag, val in item.unparsed_tags
            )
            lines.append(f"  unset/invalid tags: {ignored}")
        return "\n".join(lines)

    color = (
        "green"
        if item.reason == "compliant"
        else ("yellow" if item.reason == "partial_timestamp_mismatch" else "red")
    )
    lines = [
        f"[{color}]{escaped_name}[/{color}]",
        f"  expected: {expected}",
    ]
    for check in item.tag_checks:
        icon = "[green]✓[/green]" if check.matches else "[red]✗[/red]"
        tag_esc = escape(check.tag)
        raw_esc = escape(check.raw_value)
        lines.append(f"  {icon} {tag_esc}: {raw_esc}")
    if item.unparsed_tags:
        ignored = ", ".join(
            f"{escape(tag)}={escape(val)}" for tag, val in item.unparsed_tags
        )
        lines.append(f"  [dim]unset/invalid tags: {ignored}[/dim]")
    return "\n".join(lines)


class ComplianceApp(App[None]):
    CSS = """
    #summary_box {
        padding: 1 2;
        border: solid dodgerblue;
        margin-bottom: 1;
    }

    #results_scroll {
        height: 1fr;
        padding: 0 1;
    }

    .non_compliant_section {
        border: solid indianred;
        margin-bottom: 1;
    }

    .compliant_section {
        border: solid seagreen;
        margin-bottom: 1;
    }

    .section_body {
        padding: 0 1 1 1;
    }

    #all_compliant_banner {
        padding: 1 2;
        border: solid seagreen;
        margin-bottom: 1;
    }
    """

    TITLE = "Media Compliance Checker"
    SUB_TITLE = "pattern.json + ExifTool metadata audit (read-only)"
    BINDINGS: ClassVar[list[tuple[str, str, str]]] = [
        ("q", "quit", "Quit"),
        ("e", "expand_all", "Expand All"),
        ("c", "collapse_all", "Collapse All"),
    ]

    def __init__(self, report: AuditReport) -> None:
        super().__init__()
        self.report = report

    def _build_summary_markup(self) -> str:
        r = self.report
        lines = [
            "[b]Compliance Summary[/b]",
            (
                f"Total files: [b]{r.total_files}[/b]  |  "
                f"[green]Compliant: {r.compliant_count}[/green]  |  "
                f"[red]Non-compliant: {r.non_compliant_count}[/red]"
            ),
        ]
        if r.non_compliant_count > 0:
            lines.append("")
            lines.append("[b]Non-compliant breakdown:[/b]")
            for reason, label in NON_COMPLIANT_REASONS:
                count = len(r.by_reason(reason))
                if count > 0:
                    lines.append(f"  - {escape(label)}: [red]{count}[/red]")
        lines.append("")
        lines.append(
            f"[dim]Patterns: {escape(r.pattern_source)} | "
            f"ExifTool: {escape(r.executable)}[/dim]"
        )
        return "\n".join(lines)

    def compose(self) -> ComposeResult:
        show_parent = len(self.report.directories) > 1
        yield Header()
        yield Static(self._build_summary_markup(), id="summary_box")

        with VerticalScroll(id="results_scroll"):
            if self.report.total_files == 0:
                yield Static(
                    "[yellow]No files found in the specified directories.[/yellow]",
                    id="empty_state",
                )
            else:
                if self.report.non_compliant_count == 0:
                    yield Static(
                        "[green]All scanned files are compliant.[/green]",
                        id="all_compliant_banner",
                    )
                for reason, label in NON_COMPLIANT_REASONS:
                    grouped = self.report.by_reason(reason)
                    if not grouped:
                        continue
                    body = "\n\n".join(
                        format_audit_entry(item, show_parent=show_parent)
                        for item in grouped
                    )
                    with Collapsible(
                        title=f"{label} ({len(grouped)})",
                        collapsed=True,
                        id=f"section_{reason}",
                        classes="non_compliant_section",
                    ):
                        yield Static(body, markup=True, classes="section_body")

                compliant = self.report.by_reason("compliant")
                if compliant:
                    body = "\n\n".join(
                        format_audit_entry(item, show_parent=show_parent)
                        for item in compliant
                    )
                    with Collapsible(
                        title=f"Compliant ({len(compliant)})",
                        collapsed=True,
                        id="section_compliant",
                        classes="compliant_section",
                    ):
                        yield Static(body, markup=True, classes="section_body")

        yield Footer()

    def action_expand_all(self) -> None:
        for collapsible in self.query(Collapsible):
            collapsible.collapsed = False

    def action_collapse_all(self) -> None:
        for collapsible in self.query(Collapsible):
            collapsible.collapsed = True


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Audit filename pattern.json compliance and embedded ExifTool "
            "timestamps in a read-only TUI (non-recursive)."
        )
    )
    parser.add_argument(
        "--dir",
        required=True,
        help="Comma-separated list of directories to scan (non-recursive).",
    )
    parser.add_argument(
        "--exiftool",
        help=(
            "Path to the ExifTool executable (overrides EXIFTOOL_PATH in "
            "environment or media_metadata/v2/.env)."
        ),
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    directories = [
        Path(entry.strip()) for entry in args.dir.split(",") if entry.strip()
    ]
    if not directories:
        logger.error("No directories provided.")
        return 1

    try:
        executable = find_exiftool(args.exiftool)
    except OSError as exc:
        logger.error("%s", exc)
        return 1

    external, source_path = load_patterns_with_source()
    if external and source_path is not None:
        patterns = external
        pattern_source = str(source_path)
    else:
        patterns = BUILTIN_PATTERNS
        pattern_source = "built-in defaults"

    try:
        report = audit_directories(
            directories=directories,
            executable=executable,
            patterns=patterns,
            pattern_source=pattern_source,
        )
    except OSError as exc:
        logger.error("%s", exc)
        return 1

    ComplianceApp(report).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
