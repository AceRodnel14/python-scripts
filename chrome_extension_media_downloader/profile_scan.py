"""Link inventories and discovery order for profile downloaders."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page

T = TypeVar("T")

SCAN_OPTIONS = (("Scan as you go", "as-you-go"), ("Full scan first", "full-first"))
IG_FULL_SCAN_IDLE_SECONDS = 24.0
PACING_ENV_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("batch_size", "BATCH_SIZE"),
    ("item_delay_min", "ITEM_DELAY_MIN"),
    ("item_delay_max", "ITEM_DELAY_MAX"),
    ("delay_min", "DELAY_MIN"),
    ("delay_max", "DELAY_MAX"),
)
_DOTENV_ASSIGN_RE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)\s*=")


def parse_env_int(env: Mapping[str, str], key: str, default: int | None) -> int | None:
    """Parse an integer setting from env/.env, returning default when unset or blank."""
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as err:
        raise ValueError(
            f"Invalid {key}={raw!r} in .env; expected a whole number."
        ) from err


def resolve_pacing_values(
    prefix: str,
    env: Mapping[str, str],
    *,
    defaults: Mapping[str, int | None],
    overrides: Mapping[str, int | None] | None = None,
) -> dict[str, int | None]:
    """Resolve pacing fields with precedence: CLI override > env/.env > default."""
    cli = overrides or {}
    resolved: dict[str, int | None] = {}
    for field_name, suffix in PACING_ENV_SUFFIXES:
        cli_val = cli.get(field_name)
        if cli_val is not None:
            resolved[field_name] = cli_val
        else:
            resolved[field_name] = parse_env_int(
                env, f"{prefix}_{suffix}", defaults[field_name]
            )
    return resolved


def pacing_env_updates(
    prefix: str,
    *,
    batch_size: int | None,
    item_delay_min: int,
    item_delay_max: int,
    delay_min: int,
    delay_max: int,
) -> dict[str, str]:
    """Serialize pacing fields into prefixed .env KEY=VALUE pairs."""
    return {
        f"{prefix}_BATCH_SIZE": "" if batch_size is None else str(batch_size),
        f"{prefix}_ITEM_DELAY_MIN": str(item_delay_min),
        f"{prefix}_ITEM_DELAY_MAX": str(item_delay_max),
        f"{prefix}_DELAY_MIN": str(delay_min),
        f"{prefix}_DELAY_MAX": str(delay_max),
    }


def update_dotenv_values(path: Path, updates: Mapping[str, str]) -> bool:
    """Update or append KEY=VALUE entries in a .env file atomically.

    Preserves existing comments, blank lines, ordering, unrelated variables, and
    file permissions. Returns True if the file was created or changed.
    """
    if not updates:
        return False
    exists = path.is_file()
    original = path.read_text(encoding="utf-8") if exists else ""
    lines = original.splitlines(keepends=True)

    last_index: dict[str, int] = {}
    for idx, line in enumerate(lines):
        match = _DOTENV_ASSIGN_RE.match(line)
        if match and match.group(2) in updates:
            last_index[match.group(2)] = idx

    for key, idx in last_index.items():
        line = lines[idx]
        eol = "\r\n" if line.endswith("\r\n") else "\n"
        match = _DOTENV_ASSIGN_RE.match(line)
        lead = match.group(1) if match else ""
        lines[idx] = f"{lead}{key}={updates[key]}{eol}"

    missing = [(key, value) for key, value in updates.items() if key not in last_index]
    if missing:
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] = lines[-1] + "\n"
        for key, value in missing:
            lines.append(f"{key}={value}\n")

    new_content = "".join(lines)
    if exists and new_content == original:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = path.stat().st_mode if exists else None
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_content)
        if existing_mode is not None:
            os.chmod(tmp_path, stat.S_IMODE(existing_mode))
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def add_scan_mode(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--scan-mode",
        choices=[value for _, value in SCAN_OPTIONS],
        default="as-you-go",
        help="download while scrolling or collect all links before downloading",
    )


def repair_legacy_checkpoint(data: dict[str, Any]) -> dict[str, Any]:
    """Reopen items that the original IG checkpoint counted despite a partial save."""
    if data.get("version", 1) == 1:
        partial = set()
        for record in data.get("records", []):
            match = re.search(r"/(?:p|reel)/([^/?#]+)", record.get("url", ""))
            if not match or record.get("status") == "dry-run":
                continue
            saved = record.get("saved", 0)
            if (
                record.get("status") == "error"
                or record.get("mismatch")
                or saved <= 0
                or saved != record.get("expected")
            ):
                partial.add(match[1])
            else:
                partial.discard(match[1])
        data["completed_codes"] = sorted(set(data["completed_codes"]) - partial)
        data["failed_codes"] = sorted(set(data.get("failed_codes", [])) | partial)
    return data


@contextmanager
def profile_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            raise RuntimeError(f"Another download is using {path.name}.") from err
        yield


@contextmanager
def working_tab(
    context: BrowserContext, *, keep_open: Callable[[], bool] | None = None
) -> Iterator[Page]:
    """Own one browser page for the duration of a download."""
    from playwright.sync_api import Error as PlaywrightError

    page = context.new_page()
    try:
        yield page
    finally:
        try:
            if not page.is_closed() and (keep_open is None or not keep_open()):
                page.close()
        except PlaywrightError:
            logging.debug("Could not close the working tab", exc_info=True)


class ProfileTabs:
    """Own a listing tab and open a reusable detail tab on demand."""

    def __init__(
        self,
        context: BrowserContext,
        stack: ExitStack,
        *,
        keep_open: Callable[[], bool] | None = None,
    ) -> None:
        self._context = context
        self._stack = stack
        self._keep_open = keep_open
        self.listing = self._open()
        self._detail: Page | None = None

    def _open(self) -> Page:
        return self._stack.enter_context(
            working_tab(self._context, keep_open=self._keep_open)
        )

    def detail(self) -> Page:
        if self._detail is None or self._detail.is_closed():
            logging.info("Opening a detail tab for posts and attachments.")
            self._detail = self._open()
        return self._detail


class LinkInventory:
    """Append newly discovered permalinks once, including unfinished downloads."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        try:
            self.urls = (
                set(path.read_text(encoding="utf-8").splitlines()) if path else set()
            )
        except FileNotFoundError:
            self.urls = set()

    def remember(self, urls: list[str]) -> None:
        new = [url for url in dict.fromkeys(urls) if url not in self.urls]
        if new and self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.writelines(url + "\n" for url in new)
        self.urls.update(new)


@dataclass(frozen=True)
class GridTile:
    code: str
    href: str
    top: float
    left: float
    width: float
    height: float
    has_btn: bool

    @property
    def url(self) -> str:
        kind = "reel" if "/reel/" in self.href else "p"
        return f"https://www.instagram.com/{kind}/{self.code}/"


def matches_ig_permalink(url: str, code: str) -> bool:
    address = urlsplit(url)
    match = re.fullmatch(r"/(?:[^/]+/)?(?:p|reels?)/([^/]+)/?", address.path)
    return address.hostname in {"instagram.com", "www.instagram.com"} and bool(
        match and match[1] == code
    )


def grid_rows(
    initial: list[GridTile],
    scroll: Callable[[set[str]], list[GridTile]],
    group: Callable[[list[GridTile]], list[list[GridTile]]],
    inventory: LinkInventory,
    completed: set[str],
    paused: Callable[[], bool],
) -> Iterator[tuple[list[GridTile], list[str]]]:
    """Remember every visible tile and yield unfinished rows in display order."""
    seen: set[str] = set()
    completed_anchor = None
    width = 0
    tail: list[GridTile] = []
    batch = initial
    while (batch or tail) and not paused():
        inventory.remember([tile.url for tile in batch])
        seen.update(tile.code for tile in batch)
        rows = group(tail + batch)
        width = max(width, *(len(row) for row in rows))
        # A lazy-loaded page can stop in the middle of a visual row. Join the
        # remaining columns before charging another inter-row pacing delay.
        tail = rows.pop() if batch and len(rows[-1]) < width else []
        for row in rows:
            row_codes = [tile.code for tile in row]
            visible = [completed_anchor, *row_codes] if completed_anchor else row_codes
            if completed_anchor is None:
                completed_anchor = next(
                    (code for code in row_codes if code in completed), None
                )
            pending = [tile for tile in row if tile.code not in completed]
            if pending:
                yield pending, visible
                if paused():
                    return
        if not batch:
            return
        batch = [tile for tile in scroll(seen) if tile.code not in seen]


def rebatch_rows(
    rows: Iterator[tuple[list[GridTile], list[str]]],
    batch_size: int | None,
    paused: Callable[[], bool] | None = None,
) -> Iterator[tuple[list[GridTile], list[str]]]:
    """Regroup yielded visual rows into fixed-size batches when batch_size is set."""
    if batch_size is None:
        yield from rows
        return
    if batch_size < 1:
        raise ValueError(f"--batch-size must be >= 1 (got {batch_size}).")
    pending_tiles: list[GridTile] = []
    visible_codes: list[str] = []
    seen_codes: set[str] = set()
    for row_tiles, row_visible in rows:
        for code in row_visible:
            if code not in seen_codes:
                seen_codes.add(code)
                visible_codes.append(code)
        pending_tiles.extend(row_tiles)
        while len(pending_tiles) >= batch_size:
            batch = pending_tiles[:batch_size]
            pending_tiles = pending_tiles[batch_size:]
            yield batch, list(visible_codes)
            if paused is not None and paused():
                return
    if pending_tiles and (paused is None or not paused()):
        yield pending_tiles, list(visible_codes)


def sequence(
    items: Iterator[T], mode: str, reset: Callable[[], None], paused: Callable[[], bool]
) -> Iterator[T]:
    """Buffer discovery only for a full scan and unload the listing before replay."""
    if mode == "full-first":
        logging.info("Collecting profile links before downloading.")
        items = iter(list(items))
        if paused():
            return
        reset()
        logging.info("Discovery finished. Starting downloads from collected links.")
    yield from items
