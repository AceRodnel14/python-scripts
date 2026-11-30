import argparse
import logging
import math
import os
import re
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

# Default folders (can be overridden by --dir)
folders = r"/data"

cwd = os.getcwd()

# LOG FILES
match_log = os.path.join(cwd, "0Match.log")
notmatch_log = os.path.join(cwd, "0NotMatch.log")
changed_log = os.path.join(cwd, "0FileChanged.log")

summary = {
    "total": 0,
    "match": 0,
    "notmatch": 0,
    "skipped": 0,
    "increased": 0,
    "decreased": 0,
}

# Load external pattern.json
if __package__:
    from ._exiftool import find_exiftool, run_exiftool
    from ._files import archive_file
    from ._patterns import FilenamePattern, load_external_patterns
else:
    from _exiftool import find_exiftool, run_exiftool
    from _files import archive_file
    from _patterns import FilenamePattern, load_external_patterns

logger = logging.getLogger(__name__)


# Built-in fallback patterns
pattern_fb_space = re.compile(r"^(\d{2})(\d{2})(\d{2})\s+.*")
pattern_fb_dash = re.compile(r"^(\d{2})(\d{2})(\d{2})-.*")

# Built-in patterns (used only if pattern.json is missing)
builtin_patterns: list[FilenamePattern] = [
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
]


# Argument Parser
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Media Metadata Updater")

    parser.add_argument(
        "--workers",
        default="80",
        help="Percentage of CPU threads to use (e.g., 50, 80, 100) or 'all'",
    )

    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print detailed logs for each file instead of a progress bar",
    )

    parser.add_argument(
        "--dir",
        help="Comma-separated list of directories to scan (overrides default folders)",
    )

    parser.add_argument("--exiftool", help="Path to the ExifTool executable.")
    return parser.parse_args()


# Progress Bar
def print_progress(current: int, total: int, bar_length: int = 40) -> None:
    if total == 0:
        return
    percent = current / total
    filled = int(bar_length * percent)
    bar = "█" * filled + "░" * (bar_length - filled)
    print(
        f"\rProcessing files: |{bar}| {current}/{total} ({percent * 100:.1f}%)",
        end="",
        flush=True,
    )


# Move Helpers
def move_to_riff(fpath: str) -> Path:
    return archive_file(Path(fpath), Path(cwd) / "riff")


def move_to_failed(fpath: str) -> Path:
    return archive_file(Path(fpath), Path(cwd) / "failed")


def process_file(
    fpath: str, executable: str
) -> tuple[str, str | None, str, tuple[int, int] | None]:
    fname = os.path.basename(fpath)
    if not os.path.isfile(fpath):
        return (fname, None, "skip", None)

    try:
        size_before = os.path.getsize(fpath)
    except OSError:
        return (fname, None, "error_size_before", None)

    timestamp_str = None
    dt = None

    # Load external patterns if available
    external = load_external_patterns()
    patterns = external if external else builtin_patterns

    # Try external/builtin patterns
    for pat in patterns:
        m = pat["regex"].match(fname)
        if m:
            timestamp_str = m.group(pat["group"])
            for fmt in pat["formats"]:
                try:
                    dt = datetime.strptime(timestamp_str, fmt)
                    break
                except ValueError:
                    continue
            if dt:
                break

    # If still no match, try fallback patterns
    if not dt:
        m_fb1 = pattern_fb_space.match(fname)
        if m_fb1:
            yy, mm, dd = m_fb1.groups()
            try:
                dt = datetime(int("20" + yy), int(mm), int(dd))
                timestamp_str = f"20{yy}-{mm}-{dd}"
            except ValueError:
                moved = move_to_failed(fpath)
                return (
                    fname,
                    f"Fallback1 YYMMDD parse error → moved to {moved}",
                    "notmatch",
                    (size_before, size_before),
                )

        else:
            m_fb2 = pattern_fb_dash.match(fname)
            if m_fb2:
                yy, mm, dd = m_fb2.groups()
                try:
                    dt = datetime(int("20" + yy), int(mm), int(dd))
                    timestamp_str = f"20{yy}-{mm}-{dd}"
                except ValueError:
                    moved = move_to_failed(fpath)
                    return (
                        fname,
                        f"Fallback2 YYMMDD parse error → moved to {moved}",
                        "notmatch",
                        (size_before, size_before),
                    )
            else:
                moved = move_to_failed(fpath)
                return (
                    fname,
                    f"No pattern matched → moved to {moved}",
                    "notmatch",
                    (size_before, size_before),
                )

    # Write EXIF timestamp
    exif_timestamp = dt.strftime("%Y:%m:%d %H:%M:%S")

    result = run_exiftool(
        executable,
        "-overwrite_original",
        f"-DateTimeOriginal={exif_timestamp}",
        f"-AllDates={exif_timestamp}",
        f"-CreationTime={exif_timestamp}",
        f"-ModifyDate={exif_timestamp}",
        fpath,
        check=False,
    )

    try:
        size_after = os.path.getsize(fpath)
    except OSError:
        size_after = size_before

    if result.returncode == 0:
        return (fname, timestamp_str, "match", (size_before, size_after))

    err = result.stderr.strip()

    if "Not a valid JPG (looks more like a RIFF)" in err:
        moved = move_to_riff(fpath)
        return (
            fname,
            f"RIFF detected → moved to {moved}",
            "error",
            (size_before, size_after),
        )

    moved = move_to_failed(fpath)
    return (
        fname,
        f"Exiftool error: {err} → moved to {moved}",
        "error",
        (size_before, size_after),
    )


# Main Function
def main() -> int:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    verbose = args.verbose

    # Worker count
    total_threads = os.cpu_count() or 1

    if args.workers.lower() == "all":
        workers = total_threads
    else:
        try:
            pct = int(args.workers)
            pct = max(1, min(pct, 100))
            workers = max(1, math.floor(total_threads * (pct / 100)))
        except ValueError:
            workers = max(1, math.floor(total_threads * 0.8))

    print(f"Using {workers} worker processes out of {total_threads} available threads.")

    # Determine directories
    if args.dir:
        folder_list = [
            os.path.abspath(p.strip()) for p in args.dir.split(",") if p.strip()
        ]
        if verbose:
            print(f"Using directories from --dir: {folder_list}")
    else:
        folder_list = [f.strip() for f in folders.split(",") if f.strip()]
        if verbose:
            print(f"Using default directories: {folder_list}")

    all_files = []
    skipped_dirs = []

    # Scan directories without picking up reports from previous runs.
    reports = {match_log, notmatch_log, changed_log}
    for folder in folder_list:
        if not os.path.isdir(folder):
            logger.error("Directory not found: %s", folder)
            return 1
        else:
            for entry in os.listdir(folder):
                fpath = os.path.join(folder, entry)
                if os.path.isdir(fpath):
                    skipped_dirs.append(f"{entry} --> skipped directory\n")
                    if verbose:
                        print(f"Skipped directory: {entry}")
                    summary["skipped"] += 1
                elif os.path.isfile(fpath) and not os.path.islink(fpath):
                    path = os.path.realpath(fpath)
                    if path not in reports:
                        all_files.append(path)

    all_files = list(dict.fromkeys(all_files))
    if not all_files:
        print("Total files scanned: 0")
        return 0
    try:
        executable = find_exiftool(args.exiftool)
    except OSError as exc:
        logger.error("%s", exc)
        return 1
    if os.name == "nt":
        workers = min(workers, 61)
    errors = 0
    summary["total"] = len(all_files)

    completed = 0
    total = len(all_files)

    with (
        open(match_log, "w", encoding="utf-8") as f_match,
        open(notmatch_log, "w", encoding="utf-8") as f_notmatch,
        open(changed_log, "w", encoding="utf-8") as f_changed,
        ProcessPoolExecutor(max_workers=workers) as executor,
    ):
        f_notmatch.writelines(skipped_dirs)
        futures = {
            executor.submit(process_file, fpath, executable): fpath
            for fpath in all_files
        }

        for future in as_completed(futures):
            try:
                fname, timestamp, status, sizes = future.result()
            except OSError as exc:
                fname, timestamp, status, sizes = (
                    os.path.basename(futures[future]),
                    str(exc),
                    "error",
                    None,
                )
            completed += 1

            if verbose:
                print(f"\n--- Checking file: {fname} ---")
            else:
                print_progress(completed, total)

            if status == "match":
                f_match.write(f"{fname} --> {timestamp}\n")
                if verbose:
                    print(f"Matched timestamp: {timestamp}")
                summary["match"] += 1

            elif status == "notmatch":
                f_notmatch.write(f"{fname} --> {timestamp}\n")
                if verbose:
                    print(timestamp)
                summary["notmatch"] += 1

            elif status == "skip":
                if verbose:
                    print("Skipped (not a file).")
                summary["skipped"] += 1

            else:
                errors += 1
                message = timestamp or status
                f_notmatch.write(f"{fname} --> {message}\n")
                logger.error("%s: %s", fname, message)
                summary["notmatch"] += 1

            if sizes:
                size_before, size_after = sizes
                if size_after > size_before:
                    f_changed.write(
                        f"{fname} --> size increased ({size_before} → {size_after} bytes)\n"
                    )
                    if verbose:
                        print(
                            f"File size increased ({size_before} → {size_after} bytes)."
                        )
                    summary["increased"] += 1
                elif size_after < size_before:
                    f_changed.write(
                        f"{fname} --> size decreased ({size_before} → {size_after} bytes)\n"
                    )
                    if verbose:
                        print(
                            f"File size decreased ({size_before} → {size_after} bytes)."
                        )
                    summary["decreased"] += 1

            if verbose:
                print(f"[{completed}/{total}] Finished processing: {fname}")

    if not verbose and total > 0:
        print()

    print("\n=== Summary ===")
    print(f"Total files scanned: {summary['total']}")
    print(f"Matched: {summary['match']}")
    print(f"Not matched: {summary['notmatch']}")
    print(f"Skipped: {summary['skipped']}")
    print(f"Errors: {errors}")
    print(f"Size increased: {summary['increased']}")
    print(f"Size decreased: {summary['decreased']}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
