import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TypedDict

logger = logging.getLogger(__name__)

_TIME_DIRECTIVES = ("%H", "%I", "%M", "%S", "%X", "%T", "%r", "%R")
_SIX_DIGITS_RE = re.compile(r"^(\d{2})(\d{2})(\d{2})$")
_TRAILING_TZ_RE = re.compile(r"(?:Z|[+-]\d{2}:?\d{2})$")
_FRACTIONAL_SECONDS_RE = re.compile(r"\.\d+(?=(?:Z|[+-]\d{2}:?\d{2})?$)")


class FilenamePattern(TypedDict):
    regex: re.Pattern[str]
    group: int
    formats: list[str]


@dataclass(frozen=True)
class FilenameMatch:
    matched: bool
    pattern: str | None = None
    raw_value: str | None = None
    timestamp: datetime | None = None
    precision: Literal["date", "datetime"] | None = None
    utc_timestamp: datetime | None = None
    tz_offset_minutes: int | None = None


def load_patterns_with_source() -> tuple[list[FilenamePattern], Path | None]:
    path = Path.cwd() / "pattern.json"
    if not path.exists():
        path = Path(__file__).with_name("pattern.json")
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
        patterns: list[FilenamePattern] = [
            {
                "regex": re.compile(item["regex"]),
                "group": item.get("group", 1),
                "formats": item["formats"],
            }
            for item in data["patterns"]
        ]
        return patterns, path
    except FileNotFoundError:
        return [], None
    except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
        logger.warning("Unable to load filename patterns from %s: %s", path, exc)
        return [], None


def load_external_patterns() -> list[FilenamePattern]:
    patterns, _ = load_patterns_with_source()
    return patterns


def _format_has_time(fmt: str) -> bool:
    return any(token in fmt for token in _TIME_DIRECTIVES)


def _parse_with_format(
    value: str, fmt: str
) -> tuple[datetime, bool, datetime | None, int | None] | None:
    candidate_formats = [fmt]
    # Tolerate legacy pattern.json typo "%Y-%m-%dT%H%M%S%Z" for literal trailing "Z".
    if fmt.endswith("%Z"):
        candidate_formats.append(f"{fmt[:-2]}Z")
        candidate_formats.append(fmt[:-2])
    if fmt.endswith(("Z", "%z")):
        candidate_formats.append(fmt[:-1] if fmt.endswith("Z") else fmt[:-2])

    candidate_values = [value]
    no_tz = _TRAILING_TZ_RE.sub("", value)
    if no_tz != value:
        candidate_values.append(no_tz)
    no_frac = _FRACTIONAL_SECONDS_RE.sub("", value)
    if no_frac not in candidate_values:
        candidate_values.append(no_frac)
    no_frac_no_tz = _TRAILING_TZ_RE.sub("", no_frac)
    if no_frac_no_tz not in candidate_values:
        candidate_values.append(no_frac_no_tz)

    has_time = _format_has_time(fmt)
    for candidate_fmt in candidate_formats:
        for candidate_val in candidate_values:
            try:
                parsed = datetime.strptime(candidate_val, candidate_fmt)
            except ValueError:
                continue
            utc_dt: datetime | None = None
            tz_offset_minutes: int | None = None
            is_z_only = candidate_val.endswith("Z")
            if parsed.tzinfo is not None:
                offset = parsed.utcoffset()
                if offset is not None and not is_z_only:
                    tz_offset_minutes = int(offset.total_seconds() // 60)
                utc_dt = parsed.astimezone(UTC).replace(tzinfo=None, microsecond=0)
            elif candidate_fmt.endswith("Z") and is_z_only:
                utc_dt = parsed.replace(tzinfo=None, microsecond=0)
            normalized = parsed.replace(tzinfo=None, microsecond=0)
            return normalized, has_time, utc_dt, tz_offset_minutes
    return None


def parse_filename_timestamp(
    filename: str, patterns: Sequence[FilenamePattern]
) -> FilenameMatch:
    """Match filename against patterns and parse its expected date or timestamp.

    Trailing suffixes like `_1` or `(1)` are ignored by the regexes; fractional
    seconds are truncated so full timestamps normalize to second precision.
    When an explicit timezone (`Z`, `+0800`, `+08:00`, etc.) is present, its
    UTC instant and offset are preserved alongside the wall-clock timestamp so
    QuickTime/MP4 UTC header atoms can be compared accurately.
    """
    for pat in patterns:
        match = pat["regex"].match(filename)
        if not match:
            continue
        raw_value = match.group(pat["group"])
        formats = pat["formats"]

        for fmt in formats:
            parsed = _parse_with_format(raw_value, fmt)
            if parsed is not None:
                dt, has_time, utc_dt, tz_offset_minutes = parsed
                return FilenameMatch(
                    matched=True,
                    pattern=pat["regex"].pattern,
                    raw_value=raw_value,
                    timestamp=dt,
                    precision="datetime" if has_time else "date",
                    utc_timestamp=utc_dt,
                    tz_offset_minutes=tz_offset_minutes,
                )

        # Support legacy pattern.json entries with empty formats for YYMMDD prefixes.
        if not formats:
            six = _SIX_DIGITS_RE.match(raw_value)
            if six:
                yy, mm, dd = six.groups()
                try:
                    dt = datetime(2000 + int(yy), int(mm), int(dd))
                except ValueError:
                    pass
                else:
                    return FilenameMatch(
                        matched=True,
                        pattern=pat["regex"].pattern,
                        raw_value=raw_value,
                        timestamp=dt,
                        precision="date",
                    )

        return FilenameMatch(
            matched=True,
            pattern=pat["regex"].pattern,
            raw_value=raw_value,
            timestamp=None,
            precision=None,
        )

    return FilenameMatch(matched=False)
