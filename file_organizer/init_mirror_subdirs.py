import argparse
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Mirror top-level folders from src to dst."
    )
    parser.add_argument("--src", required=True, type=Path, help="Source directory.")
    parser.add_argument(
        "--dst", required=True, type=Path, help="Destination directory."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview folder changes."
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    try:
        source, destination = args.src.resolve(), args.dst.resolve()
        if source == destination:
            raise ValueError("Source and destination must be different directories")
        names = {entry.name for entry in source.iterdir() if entry.is_dir()}
        existing = {entry.name: entry for entry in destination.iterdir()}
        for name in sorted(names):
            path = destination / name
            if not path.is_dir() and (path.exists() or path.is_symlink()):
                raise FileExistsError(f"A destination folder is blocked by {path}")
        create = [
            destination / name
            for name in sorted(names)
            if not (destination / name).is_dir()
        ]
        remove = [
            path
            for name, path in sorted(existing.items())
            if name not in names
            and not path.is_symlink()
            and path.is_dir()
            and not any(path.iterdir())
        ]
        for path in create:
            if args.dry_run:
                print(f"Would create: {path}")
            else:
                path.mkdir()
                logger.info("Created: %s", path)
        for path in remove:
            if args.dry_run:
                print(f"Would remove empty folder: {path}")
            else:
                path.rmdir()
                logger.info("Removed empty folder: %s", path)
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
