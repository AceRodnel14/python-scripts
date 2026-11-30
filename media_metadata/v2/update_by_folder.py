import argparse
import logging
import os
import re
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

if __package__:
    from ._exiftool import (
        MEDIA_EXTENSIONS,
        TIMESTAMP_FORMAT,
        find_exiftool,
        write_timestamp,
    )
else:
    from _exiftool import (
        MEDIA_EXTENSIONS,
        TIMESTAMP_FORMAT,
        find_exiftool,
        write_timestamp,
    )

logger = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Update timestamps based on YYMMDD folder names."
    )
    parser.add_argument(
        "--dir", required=True, help="Comma-separated parent directories."
    )
    parser.add_argument(
        "--workers", default="80", help="Percentage of CPU threads or 'all'."
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview updates.")
    parser.add_argument("--exiftool", help="Path to the ExifTool executable.")
    args = parser.parse_args()
    cpu_count = os.cpu_count() or 1
    try:
        percentage = 100 if args.workers.lower() == "all" else int(args.workers)
    except ValueError:
        parser.error("--workers must be an integer percentage or 'all'")
    if not 1 <= percentage <= 100:
        parser.error("--workers must be between 1 and 100")
    args.workers = max(1, cpu_count * percentage // 100)
    if os.name == "nt":
        args.workers = min(args.workers, 61)
    return args


def find_tasks(directories: str) -> dict[Path, datetime]:
    tasks = {}
    for entry in (value.strip() for value in directories.split(",")):
        if not entry:
            continue
        for subdir in sorted(Path(entry).resolve().iterdir()):
            if not subdir.is_dir() or not re.fullmatch(r"\d{6}", subdir.name):
                continue
            try:
                timestamp = datetime.strptime(f"20{subdir.name}", "%Y%m%d")
            except ValueError:
                logger.warning("Invalid YYMMDD folder: %s", subdir)
                continue
            for path in sorted(subdir.iterdir()):
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and path.suffix.lower() in MEDIA_EXTENSIONS
                ):
                    previous = tasks.setdefault(path.resolve(), timestamp)
                    if previous != timestamp:
                        raise ValueError(f"Conflicting folder dates for {path}")
    return tasks


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    args = parse_args()
    try:
        tasks = find_tasks(args.dir)
        if args.dry_run:
            for file, timestamp in tasks.items():
                print(f"Would update {file} → {timestamp.strftime(TIMESTAMP_FORMAT)}")
            print(f"Files to update: {len(tasks)}")
            return 0
        if not tasks:
            print("Files to update: 0")
            return 0
        executable = find_exiftool(args.exiftool)
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return 1

    updated = errors = 0
    with ProcessPoolExecutor(max_workers=min(args.workers, len(tasks))) as executor:
        futures = {
            executor.submit(write_timestamp, executable, file, timestamp): file
            for file, timestamp in tasks.items()
        }
        for future in as_completed(futures):
            file = futures[future]
            try:
                future.result()
            except OSError as exc:
                logger.error("%s: %s", file, exc)
                errors += 1
            else:
                logger.info("Updated: %s", file)
                updated += 1

    print(f"Updated: {updated}\nErrors: {errors}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
