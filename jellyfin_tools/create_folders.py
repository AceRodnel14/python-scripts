"""Sync Jellyfin virtual folders (libraries) from media and alternate media roots."""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = SCRIPT_DIR / ".env"
DEFAULT_COLLECTION_TYPE = "movies"
DEFAULT_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class FolderTarget:
    name: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class LibrarySyncAction:
    name: str
    action: str  # create | update | unchanged
    paths_to_add: tuple[str, ...] = ()
    paths_to_remove: tuple[str, ...] = ()


def load_dotenv_dict(path: Path) -> dict[str, str]:
    """Read simple KEY=VALUE pairs from a .env file without mutating os.environ."""
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        loaded[key] = value
    return loaded


def library_name(folder_name: str) -> str:
    """Format a folder name into a Jellyfin library name (e.g. chaewon_kim -> CHAEWON kim)."""
    parts = folder_name.split("_")
    return " ".join([parts[0].upper(), *parts[1:]]).strip()


def normalize_path(path: str | Path) -> str:
    """Normalize redundant separators and trailing slashes for path comparisons."""
    return str(Path(path))


def _first_non_empty(*values: str | None) -> str:
    for value in values:
        if value is not None and value.strip():
            return value.strip()
    return ""


def resolve_settings(
    args: argparse.Namespace,
    env: Mapping[str, str],
) -> tuple[str, str, Path, Path | None, str]:
    """Resolve Jellyfin URL, API key, media roots, and collection type from CLI > env > .env."""
    jellyfin_url = _first_non_empty(args.url, env.get("JELLYFIN_URL"))
    api_key = _first_non_empty(
        args.api_key, env.get("JELLYFIN_API_KEY"), env.get("API_KEY")
    )
    media_raw = _first_non_empty(
        str(args.media_dir) if args.media_dir is not None else None,
        env.get("MEDIA_DIR"),
        env.get("MEDIA"),
    )
    media_alt_raw = _first_non_empty(
        str(args.media_alt_dir) if args.media_alt_dir is not None else None,
        env.get("MEDIA_ALT_DIR"),
        env.get("MEDIA_ALT"),
    )
    collection_type = (
        _first_non_empty(args.collection_type, env.get("JELLYFIN_COLLECTION_TYPE"))
        or DEFAULT_COLLECTION_TYPE
    )

    missing: list[str] = []
    if not jellyfin_url:
        missing.append("JELLYFIN_URL (or --url)")
    if not api_key:
        missing.append("JELLYFIN_API_KEY (or --api-key)")
    if not media_raw:
        missing.append("MEDIA_DIR (or --media-dir)")
    if missing:
        raise ValueError(f"Missing required configuration: {', '.join(missing)}")

    media_dir = Path(media_raw)
    media_alt_dir = Path(media_alt_raw) if media_alt_raw else None
    return jellyfin_url, api_key, media_dir, media_alt_dir, collection_type


def discover_folders(
    media_dir: Path,
    media_alt_dir: Path | None = None,
) -> list[FolderTarget]:
    """Collect unique subdirectories across media_dir and optional media_alt_dir."""
    roots = [root for root in (media_dir, media_alt_dir) if root is not None]
    for root in roots:
        if not root.is_absolute() or not root.is_dir():
            raise ValueError(f"Path must be an existing absolute directory: {root}")

    grouped_names: dict[str, str] = {}
    grouped_paths: dict[str, list[str]] = {}
    grouped_norm: dict[str, set[str]] = {}

    for root in roots:
        for entry in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
            if not entry.is_dir():
                continue
            name = library_name(entry.name)
            if not name:
                continue
            key = name.casefold()
            grouped_names.setdefault(key, name)
            paths = grouped_paths.setdefault(key, [])
            seen = grouped_norm.setdefault(key, set())
            norm = normalize_path(entry)
            if norm not in seen:
                seen.add(norm)
                paths.append(str(entry))

    return [
        FolderTarget(name=grouped_names[key], paths=tuple(grouped_paths[key]))
        for key in sorted(grouped_names)
    ]


def plan_library_sync(
    targets: Sequence[FolderTarget],
    existing_libraries: Sequence[Mapping[str, Any]],
) -> list[LibrarySyncAction]:
    """Plan virtual folder creations and path updates against existing Jellyfin libraries."""
    libraries_by_name: dict[str, Mapping[str, Any]] = {}
    for library in existing_libraries:
        raw_name = library.get("Name")
        if isinstance(raw_name, str) and raw_name.strip():
            libraries_by_name[raw_name.casefold()] = library

    actions: list[LibrarySyncAction] = []
    for target in targets:
        library = libraries_by_name.get(target.name.casefold())
        if library is None:
            actions.append(
                LibrarySyncAction(
                    name=target.name,
                    action="create",
                    paths_to_add=target.paths,
                )
            )
            continue

        existing_name = str(library["Name"])
        existing_locations = [
            str(loc) for loc in (library.get("Locations") or []) if str(loc).strip()
        ]
        existing_norm = {normalize_path(loc) for loc in existing_locations}
        desired_norm = {normalize_path(path) for path in target.paths}

        paths_to_add = tuple(
            path for path in target.paths if normalize_path(path) not in existing_norm
        )
        paths_to_remove = tuple(
            loc for loc in existing_locations if normalize_path(loc) not in desired_norm
        )

        if not paths_to_add and not paths_to_remove:
            actions.append(LibrarySyncAction(name=existing_name, action="unchanged"))
        else:
            actions.append(
                LibrarySyncAction(
                    name=existing_name,
                    action="update",
                    paths_to_add=paths_to_add,
                    paths_to_remove=paths_to_remove,
                )
            )
    return actions


class JellyfinClient:
    """Minimal stdlib HTTP client for Jellyfin VirtualFolders endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: int = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._headers = {
            "Authorization": f'MediaBrowser Token="{api_key}"',
            "Content-Type": "application/json",
        }

    def request(
        self,
        method: str,
        endpoint: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Any = None,
    ) -> Any:
        url = f"{self.base_url}{endpoint}"
        if params:
            url += "?" + urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(url, data=data, headers=self._headers, method=method)
        try:
            with urlopen(req, timeout=self.timeout) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace").strip()
            msg = f"Jellyfin returned HTTP {exc.code} for {method} {endpoint}"
            if details:
                msg += f": {details}"
            raise RuntimeError(msg) from exc
        except URLError as exc:
            raise RuntimeError(
                f"Failed to reach Jellyfin at {self.base_url}{endpoint}: {exc.reason}"
            ) from exc

    def get_virtual_folders(self) -> list[dict[str, Any]]:
        result = self.request("GET", "/Library/VirtualFolders")
        if not isinstance(result, list):
            raise TypeError(
                f"Expected a JSON list from /Library/VirtualFolders, got {type(result).__name__}"
            )
        return result

    def create_virtual_folder(
        self,
        name: str,
        collection_type: str,
        paths: Sequence[str],
    ) -> None:
        if not paths:
            raise ValueError(
                f"Cannot create library {name!r} without at least one path"
            )
        self.request(
            "POST",
            "/Library/VirtualFolders",
            params={
                "name": name,
                "collectionType": collection_type,
                "paths": paths[0],
                "refreshLibrary": "false",
            },
            body={},
        )
        for extra_path in paths[1:]:
            self.add_media_path(name, extra_path)

    def add_media_path(self, name: str, path: str) -> None:
        self.request(
            "POST",
            "/Library/VirtualFolders/Paths",
            params={"refreshLibrary": "false"},
            body={"Name": name, "Path": path},
        )

    def remove_media_path(self, name: str, path: str) -> None:
        self.request(
            "DELETE",
            "/Library/VirtualFolders/Paths",
            params={
                "name": name,
                "path": path,
                "refreshLibrary": "false",
            },
        )

    def refresh_library(self) -> None:
        self.request("POST", "/Library/Refresh", body={})


def apply_sync_actions(
    client: JellyfinClient,
    actions: Sequence[LibrarySyncAction],
    *,
    collection_type: str,
) -> int:
    """Execute planned library creations and path updates against Jellyfin."""
    changes = 0
    for item in actions:
        if item.action == "create":
            client.create_virtual_folder(item.name, collection_type, item.paths_to_add)
            changes += 1
        elif item.action == "update":
            # Add new paths before removing stale paths so a library never ends up empty.
            for path in item.paths_to_add:
                client.add_media_path(item.name, path)
                changes += 1
            for path in item.paths_to_remove:
                client.remove_media_path(item.name, path)
                changes += 1
    if changes:
        client.refresh_library()
    return changes


def format_sync_report(
    actions: Sequence[LibrarySyncAction],
    *,
    dry_run: bool,
) -> str:
    """Format a concise bulleted summary of Jellyfin library sync actions."""
    if not actions:
        return "No folders found under the configured media directories."

    created = [a for a in actions if a.action == "create"]
    updated = [a for a in actions if a.action == "update"]
    unchanged = [a for a in actions if a.action == "unchanged"]
    lines: list[str] = []

    if created:
        heading = (
            f"[DRY RUN] Would create ({len(created)}):"
            if dry_run
            else f"Created ({len(created)}):"
        )
        lines.append(heading)
        for item in created:
            lines.append(f"- {item.name}")
            for path in item.paths_to_add:
                lines.append(f"    + {path}")

    if updated:
        heading = (
            f"[DRY RUN] Would update paths ({len(updated)}):"
            if dry_run
            else f"Updated paths ({len(updated)}):"
        )
        lines.append(heading)
        for item in updated:
            lines.append(f"- {item.name}")
            for path in item.paths_to_add:
                lines.append(f"    + {path}")
            for path in item.paths_to_remove:
                lines.append(f"    - {path}")

    if unchanged:
        lines.append(f"Up to date ({len(unchanged)}):")
        for item in unchanged:
            lines.append(f"- {item.name}")

    create_label = "to create" if dry_run else "created"
    update_label = "to update" if dry_run else "updated"
    if dry_run:
        suffix = " (dry run - no changes sent to Jellyfin)"
    elif created or updated:
        suffix = " (library scan triggered)"
    else:
        suffix = " (no changes needed)"
    lines.append(
        f"Summary: {len(created)} {create_label}, {len(updated)} {update_label}, "
        f"{len(unchanged)} up to date{suffix}."
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create and sync Jellyfin virtual folders from unique subdirectories "
            "across MEDIA_DIR and optional MEDIA_ALT_DIR."
        )
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"Path to .env file (default: {DEFAULT_ENV_FILE}).",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Jellyfin base URL (overrides JELLYFIN_URL in .env).",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help="Jellyfin API key (overrides JELLYFIN_API_KEY in .env).",
    )
    parser.add_argument(
        "--media-dir",
        type=Path,
        default=None,
        help="Primary absolute media directory (overrides MEDIA_DIR in .env).",
    )
    parser.add_argument(
        "--media-alt-dir",
        type=Path,
        default=None,
        help="Optional alternate absolute media directory (overrides MEDIA_ALT_DIR in .env).",
    )
    parser.add_argument(
        "--collection-type",
        default=None,
        help=(
            "Jellyfin collectionType for newly created libraries "
            f"(overrides JELLYFIN_COLLECTION_TYPE in .env; default: {DEFAULT_COLLECTION_TYPE})."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect Jellyfin and preview library creates/path updates without modifying anything.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    env = load_dotenv_dict(args.env_file) | os.environ
    try:
        (
            jellyfin_url,
            api_key,
            media_dir,
            media_alt_dir,
            collection_type,
        ) = resolve_settings(args, env)
        targets = discover_folders(media_dir, media_alt_dir)
        client = JellyfinClient(jellyfin_url, api_key)
        existing_libraries = client.get_virtual_folders()
        actions = plan_library_sync(targets, existing_libraries)
        if not args.dry_run:
            apply_sync_actions(client, actions, collection_type=collection_type)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        logger.error("%s", exc)
        return 1

    print(format_sync_report(actions, dry_run=args.dry_run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
