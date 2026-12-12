import argparse
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar, Literal

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, Collapsible, Footer, Header, Static

if __package__:
    from ._exiftool import (
        ParsedExifTimestamp,
        find_exiftool,
        is_quicktime_utc_tag,
        parse_exif_timestamp_details,
        read_all_timestamps,
        write_timestamps_batch,
    )
    from ._files import archive_file, backup_file
    from ._patterns import (
        FilenameMatch,
        FilenamePattern,
        load_patterns_with_source,
        parse_filename_timestamp,
    )
else:
    from _exiftool import (
        ParsedExifTimestamp,
        find_exiftool,
        is_quicktime_utc_tag,
        parse_exif_timestamp_details,
        read_all_timestamps,
        write_timestamps_batch,
    )
    from _files import archive_file, backup_file
    from _patterns import (
        FilenameMatch,
        FilenamePattern,
        load_patterns_with_source,
        parse_filename_timestamp,
    )

logger = logging.getLogger(__name__)

MAX_PROGRESS_LINES = 10

BUILTIN_PATTERNS: list[FilenamePattern] = [
    {
        "regex": re.compile(
            r"^(.*)=_=(\d{4}-\d{2}-\d{2}T\d{6}(?:\.\d{3})?(?:Z|[+-]\d{2}:?\d{2})).*"
        ),
        "group": 2,
        "formats": ["%Y-%m-%dT%H%M%S.%f%z", "%Y-%m-%dT%H%M%S%z"],
    },
    {
        "regex": re.compile(
            r"^(.*)__(\d{4}-\d{2}-\d{2}T\d{6}(?:\.\d{3})?(?:Z|[+-]\d{2}:?\d{2})).*"
        ),
        "group": 2,
        "formats": ["%Y-%m-%dT%H%M%S.%f%z", "%Y-%m-%dT%H%M%S%z"],
    },
    {
        "regex": re.compile(
            r"^(.*)--[a-zA-Z0-9_]+--_(\d{4}-\d{2}-\d{2}T\d{6}(?:\.\d{3})?(?:Z|[+-]\d{2}:?\d{2})).*"
        ),
        "group": 2,
        "formats": ["%Y-%m-%dT%H%M%S.%f%z", "%Y-%m-%dT%H%M%S%z"],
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

TIMESTAMP_FIXABLE_REASONS: frozenset[AuditReason] = frozenset(
    {"missing_timestamp", "timestamp_mismatch", "partial_timestamp_mismatch"}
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

    @property
    def is_timestamp_fixable(self) -> bool:
        return (
            self.reason in TIMESTAMP_FIXABLE_REASONS
            and self.filename_match.timestamp is not None
        )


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

    @property
    def fixable_items(self) -> list[FileAudit]:
        return [item for item in self.items if item.is_timestamp_fixable]


def format_expected(fn_match: FilenameMatch) -> str:
    if fn_match.timestamp is None:
        return "<invalid>"
    if fn_match.precision == "date":
        return f"{fn_match.timestamp.strftime('%Y-%m-%d')} (YYMMDD)"
    return f"{fn_match.timestamp.strftime('%Y-%m-%d %H:%M:%S')} (timestamp)"


def _compare_tag_timestamp(
    fn_match: FilenameMatch,
    tag_name: str,
    actual: ParsedExifTimestamp,
    sibling_offsets: set[int],
) -> bool:
    assert fn_match.timestamp is not None
    assert fn_match.precision is not None
    expected = fn_match.timestamp

    # 1. Direct wall-clock comparison (ignoring timezone, matching up to second / YYMMDD).
    if fn_match.precision == "date" or not actual.has_time:
        if actual.naive.date() == expected.date():
            return True
    elif actual.naive == expected:
        return True

    # 2. Exact UTC instant match when both filename and tag carry explicit timezones.
    if (
        fn_match.precision == "datetime"
        and actual.has_time
        and fn_match.utc_timestamp is not None
        and actual.utc is not None
        and actual.utc == fn_match.utc_timestamp
    ):
        return True

    # 3. QuickTime/MP4/MOV header atoms store UTC with no timezone field.
    if (
        actual.has_time
        and actual.tz_offset_minutes is None
        and is_quicktime_utc_tag(tag_name)
    ):
        if (
            fn_match.precision == "datetime"
            and fn_match.utc_timestamp is not None
            and actual.naive == fn_match.utc_timestamp
        ):
            return True

        candidate_offsets = sorted(sibling_offsets)
        if (
            fn_match.tz_offset_minutes is not None
            and fn_match.tz_offset_minutes not in candidate_offsets
        ):
            candidate_offsets.append(fn_match.tz_offset_minutes)
        local_offset = actual.naive.replace(tzinfo=UTC).astimezone().utcoffset()
        if local_offset is not None:
            local_mins = int(local_offset.total_seconds() // 60)
            if local_mins not in candidate_offsets:
                candidate_offsets.append(local_mins)

        for offset_mins in candidate_offsets:
            shifted = actual.naive + timedelta(minutes=offset_mins)
            if fn_match.precision == "date":
                if shifted.date() == expected.date():
                    return True
            elif shifted == expected:
                return True

    return False


def evaluate_file_metadata(
    path: Path,
    fn_match: FilenameMatch,
    raw_tags: dict[str, str],
    exif_error: str | None,
) -> FileAudit:
    assert fn_match.timestamp is not None
    assert fn_match.precision is not None

    parsed_tags: list[tuple[str, str, ParsedExifTimestamp]] = []
    unparsed_tags: list[tuple[str, str]] = []
    sibling_offsets: set[int] = set()

    for tag_name, raw_value in sorted(raw_tags.items()):
        parsed = parse_exif_timestamp_details(raw_value)
        if parsed is None:
            unparsed_tags.append((tag_name, raw_value))
            continue
        parsed_tags.append((tag_name, raw_value, parsed))
        if parsed.tz_offset_minutes is not None:
            sibling_offsets.add(parsed.tz_offset_minutes)

    tag_checks: list[TagCheck] = []
    for tag_name, raw_value, parsed in parsed_tags:
        normalized = (
            parsed.naive.strftime("%Y-%m-%d %H:%M:%S")
            if parsed.has_time
            else parsed.naive.strftime("%Y-%m-%d")
        )
        matches = _compare_tag_timestamp(fn_match, tag_name, parsed, sibling_offsets)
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
    on_progress: Callable[[str, str], None] | None = None,
) -> AuditReport:
    resolved_dirs = [directory.resolve() for directory in directories]
    if on_progress is not None:
        on_progress(
            "Listing files...",
            f"Scanning {len(resolved_dirs)} directory(s) (non-recursive)",
        )
    files = collect_files(resolved_dirs)
    if on_progress is not None:
        on_progress(
            f"Checking filename patterns (0/{len(files)})...",
            f"Found {len(files)} file(s)",
        )

    parsed_matches: list[tuple[Path, FilenameMatch]] = []
    exif_targets: list[Path] = []
    for file_path in files:
        fn_match = parse_filename_timestamp(file_path.name, patterns)
        parsed_matches.append((file_path, fn_match))
        if fn_match.matched and fn_match.timestamp is not None:
            exif_targets.append(file_path)

    if on_progress is not None:
        non_pat = len(files) - len(exif_targets)
        on_progress(
            f"Reading ExifTool metadata: 0/{len(exif_targets)} (0.0%)",
            f"Pattern check done: {len(exif_targets)} matched, {non_pat} non-compliant",
        )

    def _exif_progress(done: int, total: int, latest_name: str) -> None:
        if on_progress is not None:
            pct = (done / total * 100.0) if total else 100.0
            on_progress(
                f"Reading ExifTool metadata: {done}/{total} ({pct:.1f}%)",
                f"Checked {done}/{total} — {latest_name}",
            )

    metadata_map = (
        read_all_timestamps(executable, exif_targets, on_progress=_exif_progress)
        if exif_targets
        else {}
    )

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


@dataclass(frozen=True)
class FixOutcome:
    path: Path
    ok: bool
    error: str | None = None
    error_backup: Path | None = None


def build_fix_tasks(
    items: Sequence[FileAudit],
) -> list[tuple[Path, datetime, tuple[str, ...], int | None]]:
    tasks: list[tuple[Path, datetime, tuple[str, ...], int | None]] = []
    for item in items:
        if not item.is_timestamp_fixable or item.filename_match.timestamp is None:
            continue
        mismatched_tags = tuple(
            check.tag for check in item.tag_checks if not check.matches
        )
        tasks.append(
            (
                item.path,
                item.filename_match.timestamp,
                mismatched_tags,
                item.filename_match.tz_offset_minutes,
            )
        )
    return tasks


def _describe_non_compliant_audit(audit: FileAudit) -> str:
    if audit.reason == "exiftool_error":
        return f"post-update ExifTool read error: {audit.error or 'unknown error'}"
    if audit.reason == "missing_timestamp":
        return "still missing embedded timestamp after ExifTool update"
    mismatched = [
        f"{check.tag}={check.raw_value}"
        for check in audit.tag_checks
        if not check.matches
    ]
    detail = ", ".join(mismatched[:4])
    if len(mismatched) > 4:
        detail += f", +{len(mismatched) - 4} more"
    return (
        f"still non-compliant ({audit.reason}: {detail})"
        if detail
        else f"still non-compliant ({audit.reason})"
    )


def fix_and_verify_items(
    executable: str,
    items: Sequence[FileAudit],
    batch_size: int = 25,
    on_progress: Callable[[int, int, int, int, str], None] | None = None,
) -> list[FixOutcome]:
    """Safely update timestamp-fixable files with backup + post-write verification.

    For each file:
    1. Copy source into `<source_dir>/processed/` (creating the folder if needed).
    2. Update source with ExifTool.
    3. Re-read source with ExifTool and verify compliance.
    4. If compliant, delete ONLY the backup copy in `processed/` (keep the folder).
    5. If still non-compliant or errored, move the backup copy into
       `<source_dir>/processed/error/` and delete the uncompliant source.
    """
    fixable = [
        item
        for item in items
        if item.is_timestamp_fixable and item.filename_match.timestamp is not None
    ]
    total = len(fixable)
    step = max(1, batch_size)
    outcomes: list[FixOutcome] = []
    verified_count = 0
    failed_count = 0
    processed_count = 0

    for start in range(0, total, step):
        batch = fixable[start : start + step]
        backed_up: list[tuple[FileAudit, Path]] = []

        for item in batch:
            processed_dir = item.path.parent / "processed"
            try:
                backup_path = backup_file(item.path, processed_dir)
            except OSError as exc:
                failed_count += 1
                processed_count += 1
                outcomes.append(
                    FixOutcome(
                        path=item.path,
                        ok=False,
                        error=f"Backup copy to {processed_dir} failed (source untouched): {exc}",
                    )
                )
                continue
            backed_up.append((item, backup_path))

        if not backed_up:
            if on_progress is not None:
                on_progress(
                    processed_count,
                    total,
                    verified_count,
                    failed_count,
                    f"Backup failed for batch ending at {batch[-1].path.name}",
                )
            continue

        batch_items = [item for item, _ in backed_up]
        tasks = build_fix_tasks(batch_items)
        write_results = write_timestamps_batch(executable, tasks, batch_size=len(tasks))
        write_map = {path.resolve(): (ok, err) for path, ok, err in write_results}

        verify_paths = [
            item.path
            for item, _ in backed_up
            if write_map.get(item.path.resolve(), (False, None))[0]
        ]
        verify_map = (
            read_all_timestamps(executable, verify_paths, batch_size=len(verify_paths))
            if verify_paths
            else {}
        )

        last_detail = backed_up[-1][0].path.name
        for item, backup_path in backed_up:
            resolved = item.path.resolve()
            write_ok, write_err = write_map.get(
                resolved, (False, "ExifTool returned no update status")
            )

            is_now_compliant = False
            failure_reason: str | None = None
            if not write_ok:
                failure_reason = write_err or "ExifTool update failed"
            else:
                raw_tags, exif_error = verify_map.get(
                    resolved, ({}, "ExifTool returned no metadata during verification")
                )
                post_audit = evaluate_file_metadata(
                    item.path, item.filename_match, raw_tags, exif_error
                )
                if post_audit.is_compliant:
                    is_now_compliant = True
                else:
                    failure_reason = _describe_non_compliant_audit(post_audit)

            if is_now_compliant:
                try:
                    backup_path.unlink()
                except OSError as exc:
                    failed_count += 1
                    outcomes.append(
                        FixOutcome(
                            path=item.path,
                            ok=False,
                            error=f"Updated and compliant, but failed to delete backup {backup_path}: {exc}",
                            error_backup=backup_path,
                        )
                    )
                else:
                    verified_count += 1
                    outcomes.append(FixOutcome(path=item.path, ok=True))
            else:
                error_dir = item.path.parent / "processed" / "error"
                try:
                    moved_backup = archive_file(backup_path, error_dir)
                except OSError as exc:
                    failed_count += 1
                    outcomes.append(
                        FixOutcome(
                            path=item.path,
                            ok=False,
                            error=(
                                f"{failure_reason}; failed to move backup to {error_dir} "
                                f"(source kept): {exc}"
                            ),
                            error_backup=backup_path,
                        )
                    )
                else:
                    try:
                        item.path.unlink()
                    except OSError as exc:
                        failed_count += 1
                        outcomes.append(
                            FixOutcome(
                                path=item.path,
                                ok=False,
                                error=(
                                    f"{failure_reason}; backup moved to {moved_backup}, "
                                    f"but failed to delete source: {exc}"
                                ),
                                error_backup=moved_backup,
                            )
                        )
                    else:
                        failed_count += 1
                        last_detail = (
                            f"{item.path.name} → processed/error ({failure_reason})"
                        )
                        outcomes.append(
                            FixOutcome(
                                path=item.path,
                                ok=False,
                                error=failure_reason,
                                error_backup=moved_backup,
                            )
                        )
            processed_count += 1

        if on_progress is not None:
            on_progress(
                processed_count,
                total,
                verified_count,
                failed_count,
                last_detail,
            )

    return outcomes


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


def format_progress_lines(header: str, log_lines: Sequence[str]) -> str:
    """Format progress into at least 1 and at most MAX_PROGRESS_LINES lines."""
    tail_limit = max(0, MAX_PROGRESS_LINES - 1)
    tail = list(log_lines[-tail_limit:]) if tail_limit else []
    rendered = [f"[b]{escape(header)}[/b]"]
    rendered.extend(escape(line) for line in tail)
    return "\n".join(rendered[:MAX_PROGRESS_LINES])


class ComplianceApp(App[None]):
    CSS = """
    #summary_box {
        padding: 1 2;
        border: solid dodgerblue;
        margin-bottom: 1;
    }

    #progress_box {
        padding: 1 2;
        border: solid darkorange;
        margin-bottom: 1;
        height: auto;
        max-height: 14;
    }

    #actions_bar {
        height: auto;
        margin: 0 1 1 1;
        align: left middle;
    }

    #fix_note {
        padding: 1 0 0 2;
        color: $text-muted;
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

    .hidden {
        display: none;
    }
    """

    TITLE = "Media Compliance Checker"
    SUB_TITLE = "pattern.json + ExifTool metadata audit"
    BINDINGS: ClassVar[list[tuple[str, str, str]]] = [
        ("q", "quit", "Quit"),
        ("e", "expand_all", "Expand All"),
        ("c", "collapse_all", "Collapse All"),
    ]

    def __init__(
        self,
        report: AuditReport | None = None,
        *,
        directories: Sequence[Path] | None = None,
        executable: str | None = None,
        patterns: Sequence[FilenamePattern] | None = None,
        pattern_source: str = "built-in defaults",
    ) -> None:
        super().__init__()
        if report is None and (directories is None or executable is None):
            raise ValueError("Provide either report or directories + executable.")
        self.report = report
        self._scan_dirs = list(directories) if directories is not None else []
        self._executable = executable or (report.executable if report else "")
        self._patterns = list(patterns) if patterns is not None else BUILTIN_PATTERNS
        self._pattern_source = pattern_source
        self._progress_lines: list[str] = []
        self._updating = False

    def _build_summary_markup(self, report: AuditReport) -> str:
        lines = [
            "[b]Compliance Summary[/b]",
            (
                f"Total files: [b]{report.total_files}[/b]  |  "
                f"[green]Compliant: {report.compliant_count}[/green]  |  "
                f"[red]Non-compliant: {report.non_compliant_count}[/red]"
            ),
        ]
        if report.non_compliant_count > 0:
            lines.append("")
            lines.append("[b]Non-compliant breakdown:[/b]")
            for reason, label in NON_COMPLIANT_REASONS:
                count = len(report.by_reason(reason))
                if count > 0:
                    lines.append(f"  - {escape(label)}: [red]{count}[/red]")
        lines.append("")
        lines.append(
            f"[dim]Patterns: {escape(report.pattern_source)} | "
            f"ExifTool: {escape(report.executable)}[/dim]"
        )
        return "\n".join(lines)

    def compose(self) -> ComposeResult:
        yield Header()
        if self.report is not None:
            yield Static(self._build_summary_markup(self.report), id="summary_box")
            yield Static("", id="progress_box", classes="hidden")
        else:
            yield Static(
                "[b]Compliance Summary[/b]\nScanning directories...",
                id="summary_box",
            )
            yield Static(
                format_progress_lines("Starting compliance scan...", ()),
                id="progress_box",
            )

        with Horizontal(id="actions_bar", classes="hidden"):
            yield Button(
                "Update timestamps with ExifTool",
                id="fix_timestamps_btn",
                variant="primary",
            )
            yield Static("", id="fix_note", markup=False)

        yield VerticalScroll(id="results_scroll")
        yield Footer()

    def on_mount(self) -> None:
        if self.report is not None:
            self._populate_report(self.report)
        else:
            self.run_worker(self._run_scan_worker, thread=True, exclusive=True)

    def _push_progress(self, header: str, line: str | None = None) -> None:
        if line:
            self._progress_lines.append(line)
            if len(self._progress_lines) > MAX_PROGRESS_LINES:
                self._progress_lines = self._progress_lines[-MAX_PROGRESS_LINES:]
        box = self.query_one("#progress_box", Static)
        box.remove_class("hidden")
        box.update(format_progress_lines(header, self._progress_lines))

    def _run_scan_worker(self) -> None:
        def _on_scan_progress(header: str, detail: str) -> None:
            self.call_from_thread(self._push_progress, header, detail)

        try:
            report = audit_directories(
                directories=self._scan_dirs,
                executable=self._executable,
                patterns=self._patterns,
                pattern_source=self._pattern_source,
                on_progress=_on_scan_progress,
            )
        except OSError as exc:
            self.call_from_thread(self._on_scan_error, str(exc))
            return
        self.call_from_thread(self._on_scan_complete, report)

    def _on_scan_error(self, message: str) -> None:
        self.query_one("#progress_box", Static).add_class("hidden")
        self.query_one("#summary_box", Static).update(
            f"[b]Compliance Scan Failed[/b]\n[red]{escape(message)}[/red]"
        )

    def _on_scan_complete(self, report: AuditReport) -> None:
        self.report = report
        self.query_one("#progress_box", Static).add_class("hidden")
        self.query_one("#summary_box", Static).update(
            self._build_summary_markup(report)
        )
        self._populate_report(report)

    def _populate_report(self, report: AuditReport) -> None:
        actions_bar = self.query_one("#actions_bar", Horizontal)
        fixable = report.fixable_items
        if fixable:
            only_timestamps = len(fixable) == report.non_compliant_count
            btn = self.query_one("#fix_timestamps_btn", Button)
            btn.disabled = False
            if only_timestamps:
                btn.label = f"Update {len(fixable)} timestamp issue(s) with ExifTool"
                note = (
                    "Copies to processed/, updates & verifies with ExifTool; "
                    "removes verified copies or moves failures to processed/error/."
                )
            else:
                btn.label = (
                    f"Update {len(fixable)} timestamp-only issue(s) with ExifTool"
                )
                skipped = report.non_compliant_count - len(fixable)
                note = (
                    f"Skips {skipped} non-timestamp issue(s); backs up to processed/ "
                    "and moves failures to processed/error/."
                )
            self.query_one("#fix_note", Static).update(note)
            actions_bar.remove_class("hidden")
        else:
            actions_bar.add_class("hidden")

        scroll = self.query_one("#results_scroll", VerticalScroll)
        scroll.remove_children()
        show_parent = len(report.directories) > 1
        if report.total_files == 0:
            scroll.mount(
                Static(
                    "[yellow]No files found in the specified directories.[/yellow]",
                    id="empty_state",
                )
            )
            return

        if report.non_compliant_count == 0:
            scroll.mount(
                Static(
                    "[green]All scanned files are compliant.[/green]",
                    id="all_compliant_banner",
                )
            )

        for reason, label in NON_COMPLIANT_REASONS:
            grouped = report.by_reason(reason)
            if not grouped:
                continue
            body = "\n\n".join(
                format_audit_entry(item, show_parent=show_parent) for item in grouped
            )
            scroll.mount(
                Collapsible(
                    Static(body, markup=True, classes="section_body"),
                    title=f"{label} ({len(grouped)})",
                    collapsed=True,
                    id=f"section_{reason}",
                    classes="non_compliant_section",
                )
            )

        compliant = report.by_reason("compliant")
        if compliant:
            body = "\n\n".join(
                format_audit_entry(item, show_parent=show_parent) for item in compliant
            )
            scroll.mount(
                Collapsible(
                    Static(body, markup=True, classes="section_body"),
                    title=f"Compliant ({len(compliant)})",
                    collapsed=True,
                    id="section_compliant",
                    classes="compliant_section",
                )
            )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "fix_timestamps_btn" and not self._updating:
            if self.report is None or not self.report.fixable_items:
                return
            self._updating = True
            btn = self.query_one("#fix_timestamps_btn", Button)
            btn.disabled = True
            btn.label = "Updating & verifying..."
            self._progress_lines = []
            fixable = list(self.report.fixable_items)
            self._push_progress(
                f"Updating & verifying with ExifTool: 0/{len(fixable)} (0.0%)",
                f"Backing up to processed/ and updating {len(fixable)} file(s)...",
            )
            executable = self.report.executable
            self.run_worker(
                lambda: self._run_fix_worker(executable, fixable),
                thread=True,
                exclusive=True,
            )

    def _run_fix_worker(
        self,
        executable: str,
        items: list[FileAudit],
    ) -> None:
        def _on_fix_progress(
            done: int, total: int, verified: int, failed: int, detail: str
        ) -> None:
            pct = (done / total * 100.0) if total else 100.0
            header = (
                f"Updating & verifying with ExifTool: {done}/{total} ({pct:.1f}%) "
                f"— Compliant: {verified}, Error: {failed}"
            )
            self.call_from_thread(
                self._push_progress, header, f"{done}/{total} — {detail}"
            )

        try:
            outcomes = fix_and_verify_items(
                executable, items, on_progress=_on_fix_progress
            )
        except OSError as exc:
            self.call_from_thread(self._on_fix_error, str(exc))
            return
        self.call_from_thread(self._on_fix_complete, outcomes)

    def _on_fix_error(self, message: str) -> None:
        self._updating = False
        btn = self.query_one("#fix_timestamps_btn", Button)
        btn.label = "ExifTool update failed"
        self._push_progress("ExifTool update failed", message)

    def _on_fix_complete(self, outcomes: list[FixOutcome]) -> None:
        self._updating = False
        total = len(outcomes)
        failures = [outcome for outcome in outcomes if not outcome.ok]
        verified = total - len(failures)
        btn = self.query_one("#fix_timestamps_btn", Button)
        btn.label = f"Verified {verified}/{total} (error: {len(failures)})"
        header = (
            f"ExifTool update finished: {verified}/{total} compliant "
            f"(backups deleted), {len(failures)} moved to processed/error"
        )
        self._push_progress(header)

        if failures:
            scroll = self.query_one("#results_scroll", VerticalScroll)
            entries: list[str] = []
            for outcome in failures:
                lines = [
                    f"[red]{escape(outcome.path.name)}[/red]",
                    f"  {escape(outcome.error or 'Update failed')}",
                ]
                if outcome.error_backup is not None:
                    lines.append(
                        f"  backup preserved at: {escape(str(outcome.error_backup))}"
                    )
                entries.append("\n".join(lines))
            scroll.mount(
                Collapsible(
                    Static("\n\n".join(entries), markup=True, classes="section_body"),
                    title=f"ExifTool update errors ({len(failures)})",
                    collapsed=False,
                    id="section_update_failures",
                    classes="non_compliant_section",
                ),
                before=0,
            )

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
            "timestamps in a TUI with optional batch timestamp updates (non-recursive)."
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

    for directory in directories:
        if not directory.resolve().is_dir():
            logger.error("Directory not found: %s", directory.resolve())
            return 1

    external, source_path = load_patterns_with_source()
    if external and source_path is not None:
        patterns = external
        pattern_source = str(source_path)
    else:
        patterns = BUILTIN_PATTERNS
        pattern_source = "built-in defaults"

    ComplianceApp(
        directories=directories,
        executable=executable,
        patterns=patterns,
        pattern_source=pattern_source,
    ).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
