import argparse
import filecmp
import logging
from pathlib import Path

if __package__:
    from ._exiftool import find_exiftool, run_exiftool
    from ._files import copy_without_replacing
else:
    from _exiftool import find_exiftool, run_exiftool
    from _files import copy_without_replacing

logger = logging.getLogger(__name__)


def copy_webp(source: Path, changed: Path, processed: Path) -> bool:
    target = changed / source.with_suffix(".webp").name
    original = processed / source.name
    move_original = source.suffix.lower() in {".jpg", ".jpeg"}
    if move_original and (original.exists() or original.is_symlink()):
        raise FileExistsError(
            f"Original's archive destination already exists: {original}"
        )

    created = False
    if (
        target.is_file()
        and not target.is_symlink()
        and filecmp.cmp(source, target, shallow=False)
    ):
        logger.info("Already copied: %s", target)
    else:
        copy_without_replacing(source, target)
        logger.info("Copied: %s", target)
        created = True
    if move_original:
        copy_without_replacing(source, original)
        source.unlink()
        logger.info("Archived original: %s", original)
    return created


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Find WEBP files that use another extension."
    )
    parser.add_argument(
        "--dir", required=True, help="Comma-separated directories to scan."
    )
    parser.add_argument("--exiftool", help="Path to the ExifTool executable.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    scanned = changed = errors = 0
    changed_dir = Path.cwd() / "changed"
    processed_dir = Path.cwd() / "processed"
    try:
        executable = find_exiftool(args.exiftool)
        directories = dict.fromkeys(
            Path(value.strip()).resolve()
            for value in args.dir.split(",")
            if value.strip()
        )
        files = [
            file
            for directory in directories
            if directory not in {changed_dir, processed_dir}
            for file in sorted(directory.iterdir())
            if file.is_file() and not file.is_symlink()
        ]
        for file in files:
            scanned += 1
            if file.suffix.lower() == ".webp":
                continue
            try:
                result = run_exiftool(executable, "-s3", "-FileType", str(file))
                if result.stdout.strip() in {"WEBP", "Extended WEBP"}:
                    changed_dir.mkdir(exist_ok=True)
                    processed_dir.mkdir(exist_ok=True)
                    changed += copy_webp(file, changed_dir, processed_dir)
            except OSError as exc:
                logger.error("%s: %s", file, exc)
                errors += 1
    except OSError as exc:
        logger.error("%s", exc)
        return 1

    print(
        f"Total files scanned: {scanned}\nFiles copied as WEBP: {changed}\nErrors: {errors}"
    )
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
