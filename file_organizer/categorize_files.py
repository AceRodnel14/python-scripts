#!/usr/bin/env python3
import argparse
import json
import logging
import math
import os
import tempfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

if __package__:
    from ._moves import FileMove, move_without_replacing, validate_moves
else:
    from _moves import FileMove, move_without_replacing, validate_moves

logger = logging.getLogger(__name__)
FileGroups = dict[str, list[str]]
MoveReport = dict[str, tuple[int, str]]

# ==========================
# CONFIGURABLE PREFIX
# ==========================
SUBDIR_PREFIX = "AUTO "


# ANSI colors
COLOR_NAME = "\033[96m"
COLOR_RESET = "\033[0m"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Categorize files by <name><separator><random> prefix (no recursion)."
    )
    parser.add_argument(
        "--dir", required=True, help="Directory to scan (non-recursive)."
    )
    parser.add_argument("--separator", required=True, help="Separator string.")
    parser.add_argument("--create-json", help="Write JSON summary to this file.")
    parser.add_argument(
        "--detailed", action="store_true", help="Include list of files in JSON output."
    )
    parser.add_argument(
        "--parallel-scan",
        action="store_true",
        help="Enable parallel scanning of filenames.",
    )
    parser.add_argument(
        "--workers",
        default="80",
        help="Percentage of CPU threads to use (e.g., 50, 80, 100) or 'all'",
    )
    parser.add_argument(
        "--move",
        action="store_true",
        help="Move files into categorized subdirectories.",
    )
    args = parser.parse_args()
    if not args.separator:
        parser.error("--separator must not be empty")
    return args


def compute_workers(arg_workers: str) -> int:
    total_threads = os.cpu_count() or 1

    if arg_workers.lower() == "all":
        workers = total_threads
    else:
        try:
            pct = int(arg_workers)
            pct = max(1, min(pct, 100))
            workers = max(1, math.floor(total_threads * (pct / 100)))
        except ValueError:
            workers = max(1, math.floor(total_threads * 0.8))

    logger.info(
        "Using %d worker processes out of %d available threads.", workers, total_threads
    )
    return workers


def extract_name_from_filename(filename: str, separator: str) -> tuple[str, str] | None:
    if separator not in filename:
        return None

    name = filename.split(separator, 1)[0]

    # <name> must not be empty
    if not name.strip():
        return None

    return (name, filename)


def progress_bar(processed: int, total: int) -> None:
    logger.info("Processed %d/%d files", processed, total)


def crawl_directory(
    directory: str, separator: str, parallel: bool, workers: int
) -> FileGroups:
    logger.info("Scanning directory %s with separator %r", directory, separator)
    files = sorted(entry.name for entry in Path(directory).iterdir() if entry.is_file())
    name_map: FileGroups = defaultdict(list)

    if parallel:
        logger.info("Parallel scan enabled.")
        with ProcessPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(extract_name_from_filename, name, separator)
                for name in files
            ]
            for processed, future in enumerate(as_completed(futures), start=1):
                result = future.result()
                if result:
                    name, filename = result
                    name_map[name].append(filename)
                progress_bar(processed, len(files))
    else:
        for processed, filename in enumerate(files, start=1):
            result = extract_name_from_filename(filename, separator)
            if result:
                name, filename = result
                name_map[name].append(filename)
            progress_bar(processed, len(files))

    return name_map


def shorten_path(path: str) -> str:
    parts = path.replace("\\", "/").split("/")
    if len(parts) <= 3:
        return path
    return ".../" + "/".join(parts[-3:])


def determine_destination_dirs(base_dir: str, names: list[str]) -> dict[str, str]:
    subdirs = [
        d for d in os.listdir(base_dir) if os.path.isdir(os.path.join(base_dir, d))
    ]

    result = {}

    for name in names:
        matches = [d for d in subdirs if name in d]

        if matches:
            matches.sort()
            chosen = matches[0]
            result[name] = os.path.join(base_dir, chosen)
        else:
            new_dir = os.path.join(base_dir, f"{SUBDIR_PREFIX}{name}")
            result[name] = new_dir

    return result


def print_move_summary(
    separator: str, name_map: FileGroups, dest_map: dict[str, str]
) -> None:
    print("\n===== SUMMARY =====")
    print(f"Separator: {separator}\n")

    for name, files in sorted(name_map.items()):
        colored_name = f"{COLOR_NAME}{name}{COLOR_RESET}"
        dest = dest_map[name]
        short_dest = shorten_path(dest)

        print(f"Name: {colored_name}")
        print(f"Count: {len(files)}")
        print(f"Will be moved to: {short_dest}\n")


def move_files(
    base_dir: str, name_map: FileGroups, dest_map: dict[str, str]
) -> MoveReport:
    groups: dict[str, list[FileMove]] = {
        name: [
            (Path(base_dir, file), Path(dest_map[name], file)) for file in sorted(files)
        ]
        for name, files in sorted(name_map.items())
    }
    validate_moves([move for group in groups.values() for move in group])

    report = {}
    for name, moves in groups.items():
        destination = Path(dest_map[name])
        destination.mkdir(exist_ok=True)
        for count, (source, target) in enumerate(moves, start=1):
            move_without_replacing(source, target)
            logger.info("Moved %d/%d: %s", count, len(moves), source.name)
        report[name] = (len(moves), str(destination))
    return report


def print_final_report(report: MoveReport) -> None:
    print("\n===== MOVE REPORT =====\n")

    for name, (count, dest) in sorted(report.items()):
        short_dest = shorten_path(dest)
        print(f"{name}: {count} files have been moved to {short_dest}")


def build_json_summary(
    separator: str, name_map: FileGroups, detailed: bool
) -> dict[str, object]:
    matches = []

    for name, files in sorted(name_map.items()):
        entry: dict[str, object] = {"name": name, "count": len(files)}
        if detailed:
            entry["files"] = sorted(files)

        matches.append(entry)

    return {"separator": separator, "matches": matches}


def write_json_file(path: str, data: dict[str, object]) -> None:
    destination = Path(path)
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / "summary.json"
        with staged.open("w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=4)
        staged.replace(destination)
    logger.info("JSON summary written to %s", destination)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    args = parse_args()
    try:
        run(args)
    except (OSError, EOFError) as exc:
        logger.error("%s", exc)
        return 1
    return 0


def run(args: argparse.Namespace) -> None:
    workers = compute_workers(args.workers) if args.parallel_scan else 1

    logger.info("Starting analysis...")
    name_map = crawl_directory(args.dir, args.separator, args.parallel_scan, workers)

    logger.info("Analysis complete.")

    # MOVE MODE
    if args.move:
        names = sorted(name_map.keys())
        dest_map = determine_destination_dirs(args.dir, names)

        print_move_summary(args.separator, name_map, dest_map)

        confirm = input("Proceed with moving files? Type 'yes' to continue: ").strip()
        if confirm != "yes":
            logger.info("Move operation aborted.")
            return

        report = move_files(args.dir, name_map, dest_map)
        print_final_report(report)
        return

    # JSON MODE (only if --move is NOT present)
    print("\n===== SUMMARY =====")
    print(f"Separator: {args.separator}\n")

    for name, files in sorted(name_map.items()):
        colored_name = f"{COLOR_NAME}{name}{COLOR_RESET}"
        print(f"Name: {colored_name}")
        print(f"Count: {len(files)}\n")

    summary = build_json_summary(args.separator, name_map, args.detailed)

    if args.create_json:
        write_json_file(args.create_json, summary)


if __name__ == "__main__":
    raise SystemExit(main())
