import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

TIMESTAMP_FORMAT = "%Y:%m:%d %H:%M:%S"
MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".mp4", ".mov", ".avi", ".mkv"}
DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"
EXIFTOOL_ENV_VARS = ("EXIFTOOL_PATH", "EXIFTOOL")
ALL_TIMESTAMP_FIELDS = (
    "DateTimeOriginal",
    "CreateDate",
    "CreationTime",
    "ModifyDate",
    "CreationDate",
    "ContentCreateDate",
    "DateCreated",
    "MediaCreateDate",
    "MediaModifyDate",
    "TrackCreateDate",
    "TrackModifyDate",
)
_IGNORED_JSON_TAGS = {"SourceFile", "ExifToolVersion", "Warning", "Error"}
_EXIF_ARGFILE_MARKER = "=md="
_CORE_WRITE_BASE_TAGS = {
    "DateTimeOriginal",
    "CreateDate",
    "CreationTime",
    "ModifyDate",
    "TrackCreateDate",
    "TrackModifyDate",
    "MediaCreateDate",
    "MediaModifyDate",
    "FileModifyDate",
}
_EXIF_DATETIME_RE = re.compile(
    r"^\s*(\d{4})[:-](\d{2})[:-](\d{2})"
    r"(?:[ T](\d{2}):(\d{2}):(\d{2}))?"
    r"(?:\.\d+)?"
    r"(?:\s*(Z|UTC|GMT|[+-]\d{2}:?\d{2}|DST))?\s*$"
)
_QUICKTIME_UTC_BASE_TAGS = frozenset(
    {
        "CreateDate",
        "ModifyDate",
        "MediaCreateDate",
        "MediaModifyDate",
        "TrackCreateDate",
        "TrackModifyDate",
    }
)
_QUICKTIME_ONLY_BASE_TAGS = frozenset(
    {
        "MediaCreateDate",
        "MediaModifyDate",
        "TrackCreateDate",
        "TrackModifyDate",
    }
)


@dataclass(frozen=True)
class ParsedExifTimestamp:
    naive: datetime
    has_time: bool
    utc: datetime | None = None
    tz_offset_minutes: int | None = None


def is_quicktime_utc_tag(tag_name: str) -> bool:
    """Return True when tag_name is an MP4/QuickTime header atom stored in UTC."""
    clean = tag_name.split("[", 1)[0].strip()
    if ":" in clean:
        group, base = clean.rsplit(":", 1)
        if base in _QUICKTIME_UTC_BASE_TAGS and (
            group == "QuickTime" or group.startswith("Track")
        ):
            return True
    else:
        base = clean
    return base in _QUICKTIME_ONLY_BASE_TAGS


def load_dotenv(path: Path | None = None) -> dict[str, str]:
    """Read simple KEY=VALUE pairs from a .env file without mutating os.environ."""
    env_path = path if path is not None else DEFAULT_ENV_FILE
    loaded: dict[str, str] = {}
    if not env_path.is_file():
        return loaded
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        loaded[key] = value
    return loaded


def _resolve_candidate(candidate: str, base_dir: Path | None = None) -> str | None:
    cleaned = candidate.strip()
    if not cleaned:
        return None
    expanded = os.path.expanduser(cleaned)
    if executable := shutil.which(expanded):
        return executable

    raw_path = Path(expanded)
    candidates = [raw_path]
    if base_dir is not None and not raw_path.is_absolute():
        candidates.append(base_dir / raw_path)

    for path in candidates:
        if path.is_dir():
            for name in ("exiftool", "exiftool.exe"):
                if executable := shutil.which(str(path / name)):
                    return executable
        elif executable := shutil.which(str(path)):
            return executable
    return None


def find_exiftool(override: str | None = None, env_file: Path | None = None) -> str:
    if override is not None:
        if executable := _resolve_candidate(override):
            return executable
        raise FileNotFoundError(f"ExifTool executable not found: {override}")

    for env_var in EXIFTOOL_ENV_VARS:
        configured = os.environ.get(env_var, "").strip()
        if configured:
            if executable := _resolve_candidate(configured):
                return executable
            raise FileNotFoundError(
                f"ExifTool executable not found from {env_var}: {configured}"
            )

    env_path = env_file if env_file is not None else DEFAULT_ENV_FILE
    dotenv_values = load_dotenv(env_path)
    for env_var in EXIFTOOL_ENV_VARS:
        configured = dotenv_values.get(env_var, "").strip()
        if configured:
            if executable := _resolve_candidate(configured, base_dir=env_path.parent):
                return executable
            raise FileNotFoundError(
                f"ExifTool executable not found from {env_path} ({env_var}): {configured}"
            )

    if executable := shutil.which("exiftool"):
        return executable
    for directory in (Path(__file__).resolve().parent, Path.cwd()):
        for name in ("exiftool", "exiftool.exe"):
            if executable := shutil.which(str(directory / name)):
                return executable
    raise FileNotFoundError(
        "ExifTool executable not found. Add it to PATH, set EXIFTOOL_PATH in "
        f"{env_path}, or pass --exiftool."
    )


def run_exiftool(
    executable: str, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [executable, *args], capture_output=True, text=True, check=False
    )
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "no output"
        raise OSError(f"ExifTool exited with status {result.returncode}: {detail}")
    return result


def _parse_tz_offset_minutes(token: str | None) -> int | None:
    if not token or token == "DST":
        return None
    if token in ("Z", "UTC", "GMT"):
        return 0
    sign = 1 if token[0] == "+" else -1
    digits = token[1:].replace(":", "")
    hours, minutes = int(digits[:2]), int(digits[2:4])
    if hours > 23 or minutes > 59:
        return None
    return sign * (hours * 60 + minutes)


def parse_exif_timestamp_details(raw: str) -> ParsedExifTimestamp | None:
    """Parse an ExifTool timestamp into wall-clock datetime plus optional UTC instant."""
    match = _EXIF_DATETIME_RE.match(raw)
    if not match:
        return None
    year, month, day, hour, minute, second, tz_token = match.groups()
    try:
        if hour is None:
            return ParsedExifTimestamp(
                naive=datetime(int(year), int(month), int(day)),
                has_time=False,
            )
        naive = datetime(
            int(year),
            int(month),
            int(day),
            int(hour),
            int(minute),
            int(second),
        )
    except ValueError:
        return None

    offset_minutes = _parse_tz_offset_minutes(tz_token)
    utc_dt = (
        naive - timedelta(minutes=offset_minutes)
        if offset_minutes is not None
        else None
    )
    return ParsedExifTimestamp(
        naive=naive,
        has_time=True,
        utc=utc_dt,
        tz_offset_minutes=offset_minutes,
    )


def parse_exif_timestamp(raw: str) -> tuple[datetime, bool] | None:
    """Parse an ExifTool timestamp to naive datetime (second precision), ignoring TZ.

    Returns (datetime, has_time) or None when empty, zeroed, or invalid.
    """
    parsed = parse_exif_timestamp_details(raw)
    if parsed is None:
        return None
    return parsed.naive, parsed.has_time


def _extract_entry_timestamps(
    entry: dict[str, object],
) -> tuple[dict[str, str], str | None]:
    error: str | None = None
    values: dict[str, str] = {}
    for key, raw_value in entry.items():
        base_tag = key.rsplit(":", 1)[-1]
        if base_tag == "Error":
            error = str(raw_value).strip()
            continue
        if base_tag in _IGNORED_JSON_TAGS:
            continue
        if isinstance(raw_value, list):
            for index, item in enumerate(raw_value, start=1):
                text = str(item).strip()
                if text:
                    label = f"{key}[{index}]" if len(raw_value) > 1 else key
                    values[label] = text
        elif raw_value is not None:
            text = str(raw_value).strip()
            if text:
                values[key] = text
    return values, error


def _read_timestamp_batch(
    executable: str, paths: Sequence[Path]
) -> dict[Path, tuple[dict[str, str], str | None]]:
    result = run_exiftool(
        executable,
        "-json",
        "-a",
        "-G1",
        *(f"-{field}" for field in ALL_TIMESTAMP_FIELDS),
        *(str(path) for path in paths),
        check=False,
    )
    entries: object = None
    if result.stdout.strip():
        try:
            entries = json.loads(result.stdout)
        except json.JSONDecodeError:
            entries = None

    if not isinstance(entries, list):
        if len(paths) == 1:
            detail = (
                result.stderr.strip()
                or result.stdout.strip()
                or f"ExifTool exited with status {result.returncode}"
            )
            return {paths[0].resolve(): ({}, detail)}
        combined: dict[Path, tuple[dict[str, str], str | None]] = {}
        for path in paths:
            combined.update(_read_timestamp_batch(executable, [path]))
        return combined

    output: dict[Path, tuple[dict[str, str], str | None]] = {}
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        source_file = entry.get("SourceFile")
        if isinstance(source_file, str) and source_file:
            resolved = Path(source_file).resolve()
        elif len(paths) == 1 and idx == 0:
            resolved = paths[0].resolve()
        else:
            continue
        output[resolved] = _extract_entry_timestamps(entry)

    missing = [path for path in paths if path.resolve() not in output]
    if missing:
        if len(paths) == 1:
            detail = (
                result.stderr.strip()
                or f"ExifTool returned no metadata (exit {result.returncode})"
            )
            output[paths[0].resolve()] = ({}, detail)
        else:
            for path in missing:
                output.update(_read_timestamp_batch(executable, [path]))
    return output


def read_all_timestamps(
    executable: str,
    paths: Sequence[Path],
    batch_size: int = 50,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[Path, tuple[dict[str, str], str | None]]:
    """Read all embedded media timestamp attributes for each path in batches."""
    results: dict[Path, tuple[dict[str, str], str | None]] = {}
    ordered = list(paths)
    total = len(ordered)
    step = max(1, batch_size)
    for start in range(0, total, step):
        batch = ordered[start : start + step]
        results.update(_read_timestamp_batch(executable, batch))
        if on_progress is not None:
            done = min(start + len(batch), total)
            on_progress(done, total, batch[-1].name)
    return results


def _split_marker_blocks(text: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.startswith(_EXIF_ARGFILE_MARKER):
            blocks.append(current)
            current = []
        else:
            stripped = line.strip()
            if stripped:
                current.append(stripped)
    return blocks


def _format_write_timestamp(
    timestamp: datetime, tz_offset_minutes: int | None
) -> tuple[str, str]:
    """Return (exiftool_stamp_with_offset, offset_str) matching mediadownloader."""
    if tz_offset_minutes is not None:
        tz = timezone(timedelta(minutes=tz_offset_minutes))
        aware = timestamp.replace(tzinfo=tz)
    else:
        aware = timestamp.astimezone()
    raw_offset = aware.strftime("%z")
    offset = f"{raw_offset[:3]}:{raw_offset[3:5]}"
    return aware.strftime(TIMESTAMP_FORMAT) + offset, offset


def _write_timestamp_argfile_batch(
    executable: str,
    batch: Sequence[
        tuple[Path, datetime, Sequence[str]]
        | tuple[Path, datetime, Sequence[str], int | None]
    ],
) -> list[tuple[Path, bool, str | None]]:
    lines: list[str] = []
    for index, item in enumerate(batch):
        path = item[0]
        timestamp = item[1]
        extra_tags = item[2]
        tz_offset_minutes = item[3] if len(item) > 3 else None
        ts, offset = _format_write_timestamp(timestamp, tz_offset_minutes)
        lines.extend(
            [
                "-m",
                "-overwrite_original",
                "-api",
                "QuickTimeUTC=1",
                f"-AllDates={ts}",
                f"-CreationTime={ts}",
                f"-ModifyDate={ts}",
                f"-OffsetTime*={offset}",
                f"-TrackCreateDate={ts}",
                f"-TrackModifyDate={ts}",
                f"-MediaCreateDate={ts}",
                f"-MediaModifyDate={ts}",
                f"-QuickTime:CreationDate={ts}",
                f"-QuickTime:ContentCreateDate={ts}",
                f"-FileModifyDate={ts}",
            ]
        )
        seen_extra: set[str] = set()
        for raw_tag in extra_tags:
            tag = raw_tag.split("[", 1)[0].strip()
            base = tag.rsplit(":", 1)[-1]
            if not tag or base in _CORE_WRITE_BASE_TAGS or tag in seen_extra:
                continue
            if tag in ("QuickTime:CreationDate", "QuickTime:ContentCreateDate"):
                continue
            seen_extra.add(tag)
            lines.append(f"-{tag}={ts}")
        lines.extend(
            [
                "-echo3",
                f"{_EXIF_ARGFILE_MARKER} {index}",
                "-echo4",
                f"{_EXIF_ARGFILE_MARKER} {index}",
                str(path),
            ]
        )
        if index < len(batch) - 1:
            lines.append("-execute")

    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".args", delete=False
    ) as argfile:
        argfile.write("\n".join(lines) + "\n")
        argfile_path = argfile.name

    try:
        result = run_exiftool(
            executable,
            "-charset",
            "filename=utf8",
            "-@",
            argfile_path,
            check=False,
        )
    finally:
        with suppress(OSError):
            os.unlink(argfile_path)

    out_blocks = _split_marker_blocks(result.stdout)
    err_blocks = _split_marker_blocks(result.stderr)
    outcomes: list[tuple[Path, bool, str | None]] = []
    for index, item in enumerate(batch):
        path = item[0]
        out = out_blocks[index] if index < len(out_blocks) else []
        err = err_blocks[index] if index < len(err_blocks) else []
        errors = [line for line in err if line.startswith("Error")]
        updated = any(
            "files updated" in line and not line.startswith("0") for line in out
        ) or any("files unchanged" in line and not line.startswith("0") for line in out)
        if updated and not errors:
            outcomes.append((path, True, None))
        elif errors:
            outcomes.append((path, False, "; ".join(errors)))
        else:
            detail = (
                "; ".join(out + err)
                or result.stderr.strip()[:300]
                or f"ExifTool did not update the file (exit {result.returncode})"
            )
            outcomes.append((path, False, detail))
    return outcomes


def write_timestamps_batch(
    executable: str,
    items: Sequence[
        tuple[Path, datetime, Sequence[str]]
        | tuple[Path, datetime, Sequence[str], int | None]
    ],
    batch_size: int = 25,
    on_progress: Callable[[int, int, int, int, str], None] | None = None,
) -> list[tuple[Path, bool, str | None]]:
    """Update embedded timestamps for many files using batched ExifTool argfiles."""
    ordered = list(items)
    total = len(ordered)
    step = max(1, batch_size)
    outcomes: list[tuple[Path, bool, str | None]] = []
    updated_count = 0
    failed_count = 0
    for start in range(0, total, step):
        batch = ordered[start : start + step]
        batch_results = _write_timestamp_argfile_batch(executable, batch)
        outcomes.extend(batch_results)
        batch_ok = sum(1 for _, ok, _ in batch_results if ok)
        batch_fail = len(batch_results) - batch_ok
        updated_count += batch_ok
        failed_count += batch_fail
        if on_progress is not None:
            done = min(start + len(batch), total)
            first_error = next((err for _, ok, err in batch_results if not ok), None)
            detail = (
                f"{batch[-1][0].name} (batch error: {first_error})"
                if first_error
                else batch[-1][0].name
            )
            on_progress(done, total, updated_count, failed_count, detail)
    return outcomes


def read_timestamp(executable: str, path: Path) -> datetime | None:
    result = run_exiftool(executable, "-json", "-DateTimeOriginal", str(path))
    entries = json.loads(result.stdout)
    if (
        not isinstance(entries, list)
        or len(entries) != 1
        or not isinstance(entries[0], dict)
    ):
        raise ValueError("Unexpected ExifTool timestamp response")
    value = entries[0].get("DateTimeOriginal")
    return datetime.strptime(value, TIMESTAMP_FORMAT) if value else None


def write_timestamp(executable: str, path: Path, timestamp: datetime) -> None:
    value = timestamp.strftime(TIMESTAMP_FORMAT)
    run_exiftool(
        executable,
        "-overwrite_original",
        f"-DateTimeOriginal={value}",
        f"-AllDates={value}",
        f"-CreationTime={value}",
        f"-ModifyDate={value}",
        str(path),
    )
