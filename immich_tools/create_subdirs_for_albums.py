import argparse
import json
import logging
import os
import re
from pathlib import Path, PureWindowsPath
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)
ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_folder_name(name: str) -> str:
    return ILLEGAL_CHARS.sub("", name).strip().rstrip(".")


def _is_windows_reserved(name: str) -> bool:
    if is_reserved := getattr(os.path, "isreserved", None):
        return bool(is_reserved(name))
    return PureWindowsPath(name).is_reserved()


def fetch_album_names(url: str) -> set[str]:
    request = Request(url, headers={"User-Agent": "Python-urllib"})
    with urlopen(request, timeout=10) as response:
        data = json.load(response)

    if not isinstance(data, list):
        raise TypeError("Expected a JSON array of album objects")

    names: dict[str, tuple[str, str]] = {}
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("albumName"), str):
            raise TypeError("Each album must have a string albumName")
        name = item["albumName"]
        folder = sanitize_folder_name(name)
        if not folder or (os.name == "nt" and _is_windows_reserved(folder)):
            raise ValueError(f"Album has no valid folder name: {name!r}")
        if names.setdefault(os.path.normcase(folder), (folder, name)) != (folder, name):
            raise ValueError(f"Multiple album names map to folder {folder!r}")

    return {folder for folder, _ in names.values()}


def plan_folders(base: Path, names: set[str]) -> tuple[list[Path], list[Path]]:
    existing = {entry.name: entry for entry in base.iterdir()} if base.exists() else {}
    create = []
    for name in sorted(names):
        path = base / name
        if not path.exists() and not path.is_symlink():
            create.append(path)
        elif not path.is_dir() or path.is_symlink():
            raise FileExistsError(
                f"Album folder conflicts with an existing path: {path}"
            )
    desired = {os.path.normcase(name) for name in names}
    remove = [
        entry
        for name, entry in sorted(existing.items())
        if os.path.normcase(name) not in desired
        and not entry.is_symlink()
        and entry.is_dir()
        and not any(entry.iterdir())
    ]
    return create, remove


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create album folders from an HTTP JSON response."
    )
    parser.add_argument(
        "--dir", required=True, type=Path, help="Parent directory for album folders."
    )
    parser.add_argument(
        "--url", required=True, help="HTTP endpoint returning the album list."
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Preview filesystem changes."
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    try:
        names = fetch_album_names(args.url)
        create, remove = plan_folders(args.dir, names)
        if args.dry_run:
            if not args.dir.exists():
                print(f"Would create parent directory: {args.dir}")
            for path in create:
                print(f"Would create: {path}")
            for path in remove:
                print(f"Would remove empty folder: {path}")
        else:
            args.dir.mkdir(parents=True, exist_ok=True)
            for path in create:
                path.mkdir()
                logger.info("Created: %s", path)
            for path in remove:
                path.rmdir()
                logger.info("Removed empty folder: %s", path)
    except (OSError, TypeError, ValueError) as exc:
        logger.error("%s", exc)
        return 1

    print(
        f"{len(names)} album folder(s), {len(create)} to create, {len(remove)} obsolete empty folder(s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
