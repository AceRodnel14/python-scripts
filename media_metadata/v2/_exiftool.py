import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from datetime import datetime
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
_EXIF_DATETIME_RE = re.compile(
    r"^\s*(\d{4})[:-](\d{2})[:-](\d{2})"
    r"(?:[ T](\d{2}):(\d{2}):(\d{2}))?"
    r"(?:\.\d+)?"
    r"(?:\s*(?:Z|[+-]\d{2}:?\d{2}|UTC|GMT|DST))?\s*$"
)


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


def parse_exif_timestamp(raw: str) -> tuple[datetime, bool] | None:
    """Parse an ExifTool timestamp to naive datetime (second precision), ignoring TZ.

    Returns (datetime, has_time) or None when empty, zeroed, or invalid.
    """
    match = _EXIF_DATETIME_RE.match(raw)
    if not match:
        return None
    year, month, day, hour, minute, second = match.groups()
    try:
        if hour is None:
            return datetime(int(year), int(month), int(day)), False
        return (
            datetime(
                int(year),
                int(month),
                int(day),
                int(hour),
                int(minute),
                int(second),
            ),
            True,
        )
    except ValueError:
        return None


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
    executable: str, paths: Sequence[Path], batch_size: int = 50
) -> dict[Path, tuple[dict[str, str], str | None]]:
    """Read all embedded media timestamp attributes for each path in batches."""
    results: dict[Path, tuple[dict[str, str], str | None]] = {}
    ordered = list(paths)
    step = max(1, batch_size)
    for start in range(0, len(ordered), step):
        batch = ordered[start : start + step]
        results.update(_read_timestamp_batch(executable, batch))
    return results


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
