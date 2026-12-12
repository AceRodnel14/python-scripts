import os
import shutil
import tempfile
from pathlib import Path


def copy_without_replacing(source: Path, target: Path) -> None:
    """Create a complete copy without replacing an existing target."""
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        staged = Path(directory) / "file"
        shutil.copy2(source, staged)
        if os.name == "nt":
            staged.rename(target)
        else:
            target.hardlink_to(staged)


def backup_file(source: Path, directory: Path) -> Path:
    """Copy source into directory without replacing an existing target; keep source."""
    directory.mkdir(exist_ok=True)
    target = directory / source.name
    suffix = 0
    while True:
        try:
            if os.path.lexists(target):
                raise FileExistsError(target)
            copy_without_replacing(source, target)
        except FileExistsError:
            suffix += 1
            target = directory / f"{source.stem} ({suffix}){source.suffix}"
        else:
            return target


def archive_file(source: Path, directory: Path) -> Path:
    target = backup_file(source, directory)
    source.unlink()
    return target
