import argparse
import logging
from pathlib import Path

if __package__:
    from ._exiftool import find_exiftool, run_exiftool
else:
    from _exiftool import find_exiftool, run_exiftool

logger = logging.getLogger(__name__)
FIELDS = ("DateTimeOriginal", "CreateDate", "CreationTime", "ModifyDate")


def get_timestamps(executable: str, file: Path) -> dict[str, str]:
    result = run_exiftool(executable, "-s", *(f"-{key}" for key in FIELDS), str(file))
    values = {}
    for line in result.stdout.splitlines():
        field, _, timestamp = line.partition(":")
        if field.strip() in FIELDS:
            values[field.strip()] = timestamp.strip()
    return values


def main() -> int:
    parser = argparse.ArgumentParser(
        description="List key timestamps for files (non-recursive)."
    )
    parser.add_argument(
        "--dir", required=True, help="Comma-separated directories to scan."
    )
    parser.add_argument("--exiftool", help="Path to the ExifTool executable.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    failed = False
    try:
        executable = find_exiftool(args.exiftool)
        for entry in args.dir.split(","):
            if not entry.strip():
                continue
            for file in sorted(Path(entry.strip()).resolve().iterdir()):
                if not file.is_file():
                    continue
                try:
                    values = get_timestamps(executable, file)
                except OSError as exc:
                    logger.error("%s: %s", file, exc)
                    failed = True
                    continue
                print(file.name)
                for key in FIELDS:
                    print(f"-- {key}: {values.get(key, '<Unavailable>')}")
                print()
    except OSError as exc:
        logger.error("%s", exc)
        return 1
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
