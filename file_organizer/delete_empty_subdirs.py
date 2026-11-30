import argparse
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Delete empty subdirectories in a directory."
    )
    parser.add_argument("--dir", required=True, type=Path, help="Parent directory.")
    parser.add_argument("--dry-run", action="store_true", help="Preview empty folders.")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    try:
        empty = [
            entry
            for entry in sorted(args.dir.iterdir())
            if not entry.is_symlink() and entry.is_dir() and not any(entry.iterdir())
        ]
        for entry in empty:
            print(f"Empty folder: {entry}")
        if not empty:
            print("No empty subdirectories found.")
            return 0
        if args.dry_run:
            return 0
        if (
            input("Delete these folders? Type 'yes' to continue: ").strip().lower()
            != "yes"
        ):
            logger.info("Deletion canceled.")
            return 0
        for entry in empty:
            entry.rmdir()
            logger.info("Deleted: %s", entry)
    except (OSError, EOFError) as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
