import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

TIMESTAMP_FORMAT = "%Y:%m:%d %H:%M:%S"
MEDIA_EXTENSIONS = {".jpg", ".jpeg", ".png", ".heic", ".mp4", ".mov", ".avi", ".mkv"}


def find_exiftool(override: str | None = None) -> str:
    if override is not None:
        if executable := shutil.which(override):
            return executable
        raise FileNotFoundError(f"ExifTool executable not found: {override}")

    if executable := shutil.which("exiftool"):
        return executable
    for directory in (Path(__file__).resolve().parent, Path.cwd()):
        for name in ("exiftool", "exiftool.exe"):
            if executable := shutil.which(str(directory / name)):
                return executable
    raise FileNotFoundError(
        "ExifTool executable not found. Add it to PATH or pass --exiftool."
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
