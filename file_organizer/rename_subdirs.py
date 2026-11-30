#!/usr/bin/env python3
import argparse
import logging
import os
import re
from pathlib import Path

EM_DASH = "—"
DATE_PATTERN = re.compile(r"-\d{8}_\d{6}$")
logger = logging.getLogger(__name__)


def normalized_name(name: str) -> str:
    # Treat an already normalized separator as one of the first three.
    parts = re.split(r"([ —])", DATE_PATTERN.sub("", name))
    for index in range(1, min(len(parts), 7), 2):
        parts[index] = EM_DASH
    return "".join(parts)


def plan_renames(directory: Path) -> list[tuple[Path, Path]]:
    moves = []
    destinations: set[Path] = set()
    for source in sorted(directory.iterdir()):
        if not source.is_dir() or source.is_symlink():
            continue
        name = normalized_name(source.name)
        if name == source.name:
            continue
        if not name or name in {".", ".."}:
            raise ValueError(f"Invalid destination name for {source.name}")
        destination = directory / name
        if destination in destinations or os.path.lexists(destination):
            raise FileExistsError(
                f"Destination already exists or is planned twice: {destination}"
            )
        destinations.add(destination)
        moves.append((source, destination))
    return moves


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Normalize immediate subdirectory names."
    )
    parser.add_argument("--dir", required=True, type=Path, help="Parent directory.")
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview directory renames."
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    try:
        for source, destination in plan_renames(args.dir.expanduser().resolve()):
            print(f"{source.name} → {destination.name}")
            if not args.dry_run:
                if os.path.lexists(destination):
                    raise FileExistsError(f"Destination already exists: {destination}")
                source.rename(destination)
    except (OSError, ValueError) as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
