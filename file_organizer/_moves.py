"""Plan and perform file moves without replacing a destination."""

import errno
import os
import shutil
import tempfile
from pathlib import Path

FileMove = tuple[Path, Path]


def validate_moves(moves: list[FileMove]) -> None:
    """Reject existing targets and duplicate destinations before a batch starts."""
    destinations: set[Path] = set()
    for _, destination in moves:
        key = destination.parent.resolve() / destination.name
        if os.path.lexists(destination) or key in destinations:
            raise FileExistsError(
                f"Destination already exists or is planned twice: {destination}"
            )
        if destination.parent.exists() and not destination.parent.is_dir():
            raise NotADirectoryError(destination.parent)
        destinations.add(key)


def move_without_replacing(source: Path, destination: Path) -> None:
    """Publish a complete file at a new name before removing the source."""
    original = source.lstat()
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    else:
        try:
            _publish(source, destination)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
                staged = Path(directory) / "file"
                shutil.copy2(source, staged)
                _publish(staged, destination)
        else:
            if os.name == "nt":
                return  # Rename already removed the source atomically.

    try:
        current = source.lstat()
    except FileNotFoundError:
        return
    if not os.path.samestat(original, current):
        raise OSError(f"Source changed during the move: {source}")
    source.unlink(missing_ok=True)


def _publish(source: Path, destination: Path) -> None:
    # A hard link creates a new name exclusively on POSIX. Windows rename
    # offers the same no-replacement guarantee and works on volumes without links.
    if os.name == "nt":
        source.rename(destination)
    else:
        destination.hardlink_to(source)
