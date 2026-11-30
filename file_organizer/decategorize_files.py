#!/usr/bin/env python3
import argparse
import logging
from pathlib import Path

if __package__:
    from ._moves import FileMove, move_without_replacing, validate_moves
else:
    from _moves import FileMove, move_without_replacing, validate_moves

logger = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract files from first-level subdirectories back to the parent directory."
    )
    parser.add_argument(
        "--dir", required=True, type=Path, help="Parent directory to scan."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview moves without changing files."
    )
    return parser.parse_args()


def plan_moves(base_dir: Path) -> list[FileMove]:
    moves = []
    for subdir in sorted(base_dir.iterdir()):
        if subdir.is_dir():
            moves.extend(
                (file, base_dir / file.name)
                for file in sorted(subdir.iterdir())
                if file.is_file()
            )
    return moves


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    args = parse_args()
    try:
        moves = plan_moves(args.dir)
        validate_moves(moves)
        if not moves:
            logger.info("No files found in subdirectories.")
            return 0

        print(f"Files to move: {len(moves)}")
        if (
            not args.dry_run
            and input("Proceed with moving files? Type 'yes' to continue: ").strip()
            != "yes"
        ):
            logger.info("Move operation aborted.")
            return 0

        for count, (source, destination) in enumerate(moves, start=1):
            if args.dry_run:
                print(
                    f"[DRY-RUN] Would move {count}/{len(moves)}: {source} → {destination}"
                )
            else:
                move_without_replacing(source, destination)
                logger.info("Moved %d/%d: %s", count, len(moves), source.name)
    except (OSError, EOFError) as exc:
        logger.error("%s", exc)
        return 1

    if not args.dry_run:
        print(f"{len(moves)} files have been moved to {args.dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
