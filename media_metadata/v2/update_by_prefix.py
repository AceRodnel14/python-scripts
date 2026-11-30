import argparse
import logging
import re
from datetime import datetime
from pathlib import Path

if __package__:
    from ._exiftool import (
        MEDIA_EXTENSIONS,
        TIMESTAMP_FORMAT,
        find_exiftool,
        read_timestamp,
        write_timestamp,
    )
else:
    from _exiftool import (
        MEDIA_EXTENSIONS,
        TIMESTAMP_FORMAT,
        find_exiftool,
        read_timestamp,
        write_timestamp,
    )

logger = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Update timestamps from YYMMDD filename prefixes."
    )
    parser.add_argument(
        "--dir", required=True, help="Comma-separated directories to scan."
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview updates.")
    parser.add_argument("--exiftool", help="Path to the ExifTool executable.")
    return parser.parse_args()


def find_tasks(directories: str) -> dict[Path, datetime]:
    tasks = {}
    for entry in (value.strip() for value in directories.split(",")):
        if not entry:
            continue
        for path in sorted(Path(entry).resolve().iterdir()):
            if (
                not path.is_file()
                or path.is_symlink()
                or path.suffix.lower() not in MEDIA_EXTENSIONS
            ):
                continue
            match = re.match(r"\d{6}", path.name)
            if match is None:
                continue
            try:
                timestamp = datetime.strptime(f"20{match[0]}", "%Y%m%d")
            except ValueError:
                logger.warning("Invalid YYMMDD prefix: %s", path)
                continue
            tasks[path.resolve()] = timestamp
    return tasks


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    args = parse_args()
    try:
        tasks = find_tasks(args.dir)
        if not tasks:
            print("Files to update: 0")
            return 0
        executable = find_exiftool(args.exiftool)
    except OSError as exc:
        logger.error("%s", exc)
        return 1

    updated = errors = skipped = planned = 0
    for path, timestamp in tasks.items():
        try:
            existing = read_timestamp(executable, path)
            if existing == timestamp:
                skipped += 1
            elif args.dry_run:
                print(f"Would update {path} → {timestamp.strftime(TIMESTAMP_FORMAT)}")
                planned += 1
            else:
                write_timestamp(executable, path, timestamp)
                logger.info("Updated: %s", path)
                updated += 1
        except (OSError, ValueError) as exc:
            logger.error("%s: %s", path, exc)
            errors += 1

    print(f"Would update: {planned}" if args.dry_run else f"Updated: {updated}")
    print(f"Already correct: {skipped}\nErrors: {errors}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
