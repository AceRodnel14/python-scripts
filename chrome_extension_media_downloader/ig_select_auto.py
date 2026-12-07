#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "playwright==1.64.1",
# ]
# ///
"""Select specific Instagram posts/reels visually in Chrome and download them in batches.

Two-step workflow in a single Chrome window (default CDP port 9225, reusing the same
Chrome profile so Instagram login and the Media Downloader extension are preserved):

  1. Select phase: opens the target profile URL in visible Chrome and injects a `+`
     button (turning into a green `✓` once added) on every post/reel tile. Selections
     (and manual URL pastes from `ig_select.py`) are stored in a JSON list file under
     `chrome_extension_media_downloader/lists/<name>.json` (git-ignored).
  2. Download phase: removes the selection overlay, stays in the same Chrome window,
     and downloads the pending URLs in batches of 5 (default) with randomized 5–30s
     delays between posts and randomized 5–10 whole-minute delays between batches.

Usage:
    # Interactive select then download in the same Chrome window
    uv run chrome_extension_media_downloader/ig_select_auto.py \
      --url https://www.instagram.com/<user>/ --cdp-port 9225

    # Select only (save JSON list and exit)
    uv run chrome_extension_media_downloader/ig_select_auto.py \
      --mode select --url https://www.instagram.com/<user>/ --list-file lists/user.json

    # Download an existing JSON (or .txt) list directly
    uv run chrome_extension_media_downloader/ig_select_auto.py \
      --mode download --list-file lists/user.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("ig_select_auto")
browser_log = logging.getLogger("ig_select_auto.browser")

CDP_HOST_DEFAULT = "127.0.0.1"
CDP_PORT_DEFAULT = 9225
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = SCRIPT_DIR / ".env"
DEFAULT_LOG_FILE = SCRIPT_DIR / "ig_select_auto.log"
DEFAULT_SUMMARY_FILE = SCRIPT_DIR / "ig_select_auto_summary.txt"
DEFAULT_STATE_DIR = SCRIPT_DIR / ".state"
DEFAULT_CONTROL_FILE = DEFAULT_STATE_DIR / "ig_select_control.json"
DEFAULT_LISTS_DIR = SCRIPT_DIR / "lists"
DEFAULT_PROFILE_DIR = Path.home() / ".mediadownloader-chrome-profile"


def find_default_extension_dir() -> Path | None:
    """Return the first unpacked media-downloader directory with manifest.json, if found."""
    candidates = (
        SCRIPT_DIR.parent,
        SCRIPT_DIR.parent.parent / "chrome-extensions" / "media-downloader",
        SCRIPT_DIR.parent.parent.parent / "chrome-extensions" / "media-downloader",
    )
    for candidate in candidates:
        if (candidate / "manifest.json").is_file():
            return candidate
    return None


DEFAULT_BATCH_SIZE = 5
DEFAULT_DELAY_MIN_MINUTES = 5
DEFAULT_DELAY_MAX_MINUTES = 10
DEFAULT_ITEM_DELAY_MIN_SECONDS = 5
DEFAULT_ITEM_DELAY_MAX_SECONDS = 30

LOGIN_RE = re.compile(r"/accounts/login", re.IGNORECASE)
POST_URL_RE = re.compile(r"/(p|reel|tv)/([^/?#]+)", re.IGNORECASE)
RESERVED_PATHS = {
    "accounts",
    "challenge",
    "direct",
    "explore",
    "reels",
    "stories",
    "p",
    "reel",
    "tv",
    "about",
    "legal",
    "developer",
}
PAGE_ERROR_PATTERNS = (
    re.compile(r"something went wrong", re.IGNORECASE),
    re.compile(r"sorry,\s+this page isn['’]t available", re.IGNORECASE),
    re.compile(r"page isn['’]t working", re.IGNORECASE),
    re.compile(r"there was a problem loading", re.IGNORECASE),
    re.compile(r"please wait a few minutes before you try again", re.IGNORECASE),
    re.compile(r"couldn['’]t refresh feed", re.IGNORECASE),
    re.compile(r"this site can['’]t be reached", re.IGNORECASE),
    re.compile(r"no internet", re.IGNORECASE),
    re.compile(r"try again later", re.IGNORECASE),
    re.compile(r"this account is private", re.IGNORECASE),
)

DOWNLOADING_COUNT_RE = re.compile(r"Downloading\s+(\d+)\s+files?", re.IGNORECASE)
SAVED_OF_RE = re.compile(r"Saved\s+(\d+)\s+of\s+(\d+)\s+files?", re.IGNORECASE)
ONLY_OF_RE = re.compile(r"Only\s+(\d+)\s+of\s+(\d+)\s+files?\s+saved", re.IGNORECASE)


def configure_logging(log_file: Path, verbose: bool = False) -> None:
    """Configure terminal + always-overwritten session log file."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")

    file_handler = logging.FileHandler(log_file, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream_handler.setFormatter(formatter)

    log.handlers.clear()
    log.setLevel(logging.DEBUG)
    log.propagate = False
    log.addHandler(file_handler)
    log.addHandler(stream_handler)

    browser_log.handlers.clear()
    browser_log.setLevel(logging.DEBUG)
    browser_log.propagate = False
    browser_log.addHandler(file_handler)
    if verbose:
        browser_log.addHandler(stream_handler)


@dataclass(frozen=True)
class ToastState:
    kind: str  # progress | date_set | warning | error | unknown
    text: str
    bg: str = ""
    seq: int = 0


@dataclass(frozen=True)
class SelectedPost:
    code: str
    kind: str  # p | reel | tv
    url: str
    status: str = "pending"  # pending | completed | warning | error


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def extract_profile_username(url: str) -> str | None:
    """Return the Instagram username for a profile, /reels/, or /<user>/p|reel/ URL."""
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url.strip())
    host = parsed.netloc.lower()
    if "instagram.com" not in host:
        return None
    if LOGIN_RE.search(parsed.path):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts or parts[0].lower() in RESERVED_PATHS:
        return None
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2 and parts[1].lower() == "reels":
        return parts[0]
    if len(parts) >= 3 and parts[1].lower() in ("p", "reel", "tv"):
        return parts[0]
    return None


def normalize_target_url(url: str) -> str:
    """Normalize a target Instagram URL (profile, /reels/, or home)."""
    raw = (url or "").strip()
    if not raw:
        return "https://www.instagram.com/"
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "www.instagram.com").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return f"{scheme}://{netloc}/"
    if len(parts) == 2 and parts[1].lower() == "reels":
        return f"{scheme}://{netloc}/{parts[0]}/reels/"
    return f"{scheme}://{netloc}/{'/'.join(parts)}/"


def parse_post_url(raw: str) -> SelectedPost | None:
    """Parse an Instagram post/reel URL or href into a canonical SelectedPost."""
    text = (raw or "").strip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("/"):
        path = urllib.parse.urlsplit(text).path
    else:
        parsed = urllib.parse.urlsplit(text)
        if parsed.netloc and "instagram.com" not in parsed.netloc.lower():
            return None
        path = parsed.path
    match = POST_URL_RE.search(path)
    if not match:
        return None
    kind = match.group(1).lower()
    code = match.group(2)
    if not code:
        return None
    return SelectedPost(
        code=code,
        kind=kind,
        url=f"https://www.instagram.com/{kind}/{code}/",
    )


def default_list_path_for(
    lists_dir: Path, url: str = "", fallback_name: str = "selected_posts"
) -> Path:
    """Return a default .json list path derived from the Instagram URL."""
    username = extract_profile_username(url)
    stem = username or fallback_name
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]", "_", stem.lower()).strip("_") or "selected"
    return lists_dir / f"{safe_stem}.json"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def _empty_list_doc(target_url: str = "") -> dict[str, Any]:
    return {
        "version": 1,
        "target_url": target_url,
        "updated_at": _now_iso(),
        "status": "idle",
        "batches_completed": 0,
        "saved_posts": 0,
        "total_saved_media": 0,
        "total_expected_media": 0,
        "warnings": [],
        "errors": [],
        "mismatches": [],
        "records": [],
        "items": [],
    }


def _normalize_item_entry(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        parsed = parse_post_url(raw)
        if parsed is None:
            return None
        return {
            "code": parsed.code,
            "kind": parsed.kind,
            "url": parsed.url,
            "status": "pending",
            "added_at": _now_iso(),
        }
    if not isinstance(raw, dict):
        return None
    parsed = parse_post_url(str(raw.get("url", "")))
    code = str(raw.get("code", "")).strip() or (parsed.code if parsed else "")
    kind = str(raw.get("kind", "")).strip().lower() or (parsed.kind if parsed else "p")
    if not code:
        return None
    if kind not in ("p", "reel", "tv"):
        kind = "p"
    url = f"https://www.instagram.com/{kind}/{code}/"
    status = str(raw.get("status", "pending")).strip().lower()
    if status not in ("pending", "completed", "warning", "error"):
        status = "pending"
    entry: dict[str, Any] = {
        "code": code,
        "kind": kind,
        "url": url,
        "status": status,
        "added_at": str(raw.get("added_at") or _now_iso()),
    }
    for extra in ("downloaded_at", "saved", "expected", "detail"):
        if extra in raw and raw[extra] is not None:
            entry[extra] = raw[extra]
    return entry


def load_list_doc(path: Path, *, target_url: str = "") -> dict[str, Any]:
    """Load a JSON list document (or import a newline-delimited .txt list)."""
    if not path.is_file():
        return _empty_list_doc(target_url=target_url)
    raw_text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_text:
        return _empty_list_doc(target_url=target_url)

    doc = _empty_list_doc(target_url=target_url)
    # Try JSON first (supports both object doc and plain JSON array of URLs/items).
    try:
        loaded = json.loads(raw_text)
    except json.JSONDecodeError:
        loaded = None

    raw_items: list[Any] = []
    if isinstance(loaded, dict):
        for key in (
            "target_url",
            "updated_at",
            "status",
            "batches_completed",
            "saved_posts",
            "total_saved_media",
            "total_expected_media",
            "warnings",
            "errors",
            "mismatches",
            "records",
        ):
            if key in loaded:
                doc[key] = loaded[key]
        if isinstance(loaded.get("items"), list):
            raw_items = loaded["items"]
        elif isinstance(loaded.get("urls"), list):
            raw_items = loaded["urls"]
    elif isinstance(loaded, list):
        raw_items = loaded
    else:
        # Fallback: newline-delimited plain text URLs.
        raw_items = raw_text.splitlines()

    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items:
        entry = _normalize_item_entry(raw)
        if entry is None or entry["code"] in seen:
            continue
        seen.add(entry["code"])
        deduped.append(entry)
    doc["items"] = deduped
    if target_url and not doc.get("target_url"):
        doc["target_url"] = target_url
    return doc


def save_list_doc(path: Path, doc: dict[str, Any]) -> None:
    """Atomically write the JSON list document."""
    doc["version"] = 1
    doc["updated_at"] = _now_iso()
    _atomic_write_text(path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")


def load_list_file(path: Path) -> list[SelectedPost]:
    """Read deduplicated SelectedPost entries from a JSON (or .txt) list file."""
    doc = load_list_doc(path)
    return [
        SelectedPost(
            code=item["code"],
            kind=item["kind"],
            url=item["url"],
            status=item.get("status", "pending"),
        )
        for item in doc.get("items", [])
    ]


def add_urls_to_list_file(
    path: Path, raw_text: str, *, target_url: str = ""
) -> tuple[int, int, list[str], dict[str, Any]]:
    """Parse newline-separated URLs and merge them into a JSON list file.

    Returns (added_count, duplicate_count, invalid_lines, updated_doc).
    """
    doc = load_list_doc(path, target_url=target_url)
    items: list[dict[str, Any]] = list(doc.get("items", []))
    existing_codes = {item["code"] for item in items}

    added = 0
    duplicates = 0
    invalid: list[str] = []

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = parse_post_url(line)
        if parsed is None:
            invalid.append(line)
            continue
        if parsed.code in existing_codes:
            duplicates += 1
            continue
        existing_codes.add(parsed.code)
        items.append(
            {
                "code": parsed.code,
                "kind": parsed.kind,
                "url": parsed.url,
                "status": "pending",
                "added_at": _now_iso(),
            }
        )
        added += 1

    doc["items"] = items
    if added > 0 or not path.is_file():
        save_list_doc(path, doc)
    return added, duplicates, invalid, doc


def toggle_url_in_list_file(
    path: Path, raw_url: str, *, target_url: str = ""
) -> tuple[bool, list[SelectedPost]]:
    """Toggle raw_url in the JSON list file.

    - Absent -> added as 'pending' (returns True).
    - Present as 'pending'/'error' -> removed (returns False).
    - Present as 'completed'/'warning' -> re-queued as 'pending' (returns True).
    """
    parsed = parse_post_url(raw_url)
    if parsed is None:
        return False, load_list_file(path)

    doc = load_list_doc(path, target_url=target_url)
    items: list[dict[str, Any]] = list(doc.get("items", []))

    existing_idx = next(
        (i for i, it in enumerate(items) if it["code"] == parsed.code), None
    )
    if existing_idx is None:
        items.append(
            {
                "code": parsed.code,
                "kind": parsed.kind,
                "url": parsed.url,
                "status": "pending",
                "added_at": _now_iso(),
            }
        )
        added = True
    else:
        existing_status = items[existing_idx].get("status", "pending")
        if existing_status in ("completed", "warning"):
            items[existing_idx]["status"] = "pending"
            added = True
        else:
            items.pop(existing_idx)
            added = False

    doc["items"] = items
    save_list_doc(path, doc)
    return added, load_list_file(path)


def clear_pending_in_list_file(path: Path) -> list[SelectedPost]:
    """Remove all non-completed (pending/error) items from the JSON list file."""
    if not path.is_file():
        return []
    doc = load_list_doc(path)
    doc["items"] = [
        it
        for it in doc.get("items", [])
        if it.get("status") in ("completed", "warning")
    ]
    save_list_doc(path, doc)
    return load_list_file(path)


def reset_list_progress(path: Path) -> dict[str, Any]:
    """Reset all items in the JSON list back to 'pending' (--fresh)."""
    doc = load_list_doc(path)
    for it in doc.get("items", []):
        it["status"] = "pending"
        it.pop("downloaded_at", None)
        it.pop("saved", None)
        it.pop("expected", None)
        it.pop("detail", None)
    doc["status"] = "idle"
    doc["batches_completed"] = 0
    doc["saved_posts"] = 0
    doc["total_saved_media"] = 0
    doc["total_expected_media"] = 0
    doc["warnings"] = []
    doc["errors"] = []
    doc["mismatches"] = []
    doc["records"] = []
    save_list_doc(path, doc)
    return doc


def chunk_items(
    items: list[SelectedPost], batch_size: int = DEFAULT_BATCH_SIZE
) -> list[list[SelectedPost]]:
    """Split selected posts into sequential batches of at most batch_size."""
    if batch_size <= 0:
        raise ValueError(f"--batch-size must be >= 1 (got {batch_size}).")
    return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]


def choose_batch_delay_minutes(min_minutes: int, max_minutes: int) -> int:
    """Return a randomized whole-number delay in minutes within [min_minutes, max_minutes]."""
    if min_minutes < 0 or max_minutes < 0:
        raise ValueError("Delay minutes must be non-negative.")
    if min_minutes > max_minutes:
        raise ValueError(
            f"--delay-min ({min_minutes}) cannot exceed --delay-max ({max_minutes})."
        )
    return random.randint(min_minutes, max_minutes)


def choose_item_delay_seconds(min_seconds: int, max_seconds: int) -> int:
    """Return a randomized whole-number delay in seconds within [min_seconds, max_seconds]."""
    if min_seconds < 0 or max_seconds < 0:
        raise ValueError("Item delay seconds must be non-negative.")
    if min_seconds > max_seconds:
        raise ValueError(
            f"--item-delay-min ({min_seconds}) cannot exceed --item-delay-max ({max_seconds})."
        )
    return random.randint(min_seconds, max_seconds)


def classify_toast(text: str, bg: str = "", seq: int = 0) -> ToastState:
    """Classify a Media Downloader toast message."""
    t = text.strip()
    if not t:
        return ToastState("unknown", "", bg, seq)
    if t.startswith("Downloading") or "The dates are set when they are done" in t:
        return ToastState("progress", t, bg, seq)
    if t.startswith("Saved "):
        if "Date set." in t or "Dates set." in t:
            return ToastState("date_set", t, bg, seq)
        if "not set:" in t or "Date not set" in t:
            return ToastState("warning", t, bg, seq)
        return ToastState("date_set", t, bg, seq)
    if t.startswith("Only ") or "failed" in t.lower() or "error" in t.lower():
        return ToastState("error", t, bg, seq)
    m = re.match(r"rgba?\((\d+),\s*(\d+),\s*(\d+)", bg)
    if m:
        r, g, b = (int(x) for x in m.groups())
        if r > 150 and g < 90 and b < 90:
            return ToastState("error", t, bg, seq)
        if r > 150 and 80 <= g <= 140 and b < 60:
            return ToastState("warning", t, bg, seq)
    return ToastState("unknown", t, bg, seq)


def parse_progress_expected(text: str) -> int | None:
    """Extract expected file count from Media Downloader's 'Downloading N file(s)...' toast."""
    m = DOWNLOADING_COUNT_RE.search(text or "")
    return int(m.group(1)) if m else None


def parse_toast_counts(
    text: str, kind: str, progress_expected: int | None = None
) -> tuple[int, int]:
    """Return (saved, expected) media counts parsed from a terminal Media Downloader toast."""
    t = (text or "").strip()
    m = SAVED_OF_RE.search(t)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = ONLY_OF_RE.search(t)
    if m:
        return int(m.group(1)), int(m.group(2))
    if t.startswith("Saved "):
        expected = progress_expected if progress_expected is not None else 1
        return 1, expected
    if kind == "error":
        return 0, progress_expected or 0
    return 0, progress_expected or 0


def format_duration(seconds: int) -> str:
    """Format a non-negative duration in seconds as a human-readable string."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def pluralize(count: int, singular: str, plural: str | None = None) -> str:
    """Return singular or plural noun for count."""
    if count == 1:
        return f"{count} {singular}"
    return f"{count} {plural or singular + 's'}"


def write_select_summary(
    summary_file: Path,
    *,
    status: str,
    target_url: str,
    list_file: Path,
    total_queued: int,
    pending_count: int,
    batches_completed: int,
    total_batches: int,
    saved_posts: int,
    total_saved_media: int,
    total_expected_media: int,
    warnings_count: int,
    errors_count: int,
    mismatches_count: int,
    records: list[dict[str, Any]],
    note: str = "",
    elapsed_seconds: int | None = None,
) -> None:
    """Atomically write the plain-text selective download summary file."""
    match_label = (
        "MATCH"
        if total_saved_media == total_expected_media and mismatches_count == 0
        else "MISMATCH"
    )
    lines = [
        f"Status: {status}",
        f"Target: {target_url or '(from list file)'}",
        f"List file: {list_file}",
        f"Total URLs in list: {total_queued} (pending: {pending_count})",
        f"Batches completed: {batches_completed}/{total_batches}",
        f"Total posts downloaded: {saved_posts}",
        f"Total media expected: {total_expected_media}",
        f"Total media downloaded: {total_saved_media} ({match_label})",
        f"Warnings: {warnings_count} | Errors: {errors_count} | Mismatches: {mismatches_count}",
    ]
    if note:
        lines.append(f"Note: {note}")
    lines.append("")
    lines.append("Posts:")
    if not records:
        lines.append("  (none yet)")
    else:
        for rec in records:
            if rec.get("kind") == "resume_marker":
                lines.append(
                    f"--- Resumed at {rec.get('resumed_at', '?')} "
                    f"(skipped {rec.get('skipped_count', 0)} previously downloaded) ---"
                )
                continue
            tag = f" [{rec['tag']}]" if rec.get("tag") else ""
            flag = " [MISMATCH]" if rec["mismatch"] else ""
            detail = f" — {rec['detail']}" if rec["detail"] else ""
            lines.append(
                f"- Batch {rec['batch']}, Item {rec['index']}: {rec['url']} [{rec['status']}]{tag} "
                f"media: {rec['saved']}/{rec['expected']}{flag}{detail}"
            )
    status_line = f"  Status: {status}"
    if elapsed_seconds is not None:
        status_line += f" (elapsed: {format_duration(elapsed_seconds)})"
    lines.extend(
        [
            "",
            "Summary:",
            status_line,
            (
                f"  Downloaded: {pluralize(saved_posts, 'post')}, "
                f"{pluralize(total_saved_media, 'media file')} "
                f"(expected {total_expected_media} — {match_label}) "
                f"across {pluralize(batches_completed, 'batch', 'batches')}"
            ),
            (
                f"  Issues: {pluralize(warnings_count, 'warning')}, "
                f"{pluralize(errors_count, 'error')}, "
                f"{pluralize(mismatches_count, 'mismatch', 'mismatches')}"
            ),
        ]
    )
    if note:
        lines.append(f"  Note: {note}")
    _atomic_write_text(summary_file, "\n".join(lines) + "\n")


def detect_page_error(body_text: str) -> str | None:
    """Return the matched Instagram/browser error banner text, if present."""
    for pat in PAGE_ERROR_PATTERNS:
        m = pat.search(body_text)
        if m:
            return m.group(0)
    return None


def read_page_error(page: Any) -> str | None:
    """Check the current page body for known Instagram/network error messages."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        text = page.evaluate("() => (document.body && document.body.innerText) || ''")
    except PlaywrightError:
        log.debug("Could not read page body text", exc_info=True)
        return None
    return detect_page_error(text) if isinstance(text, str) else None


def load_dotenv(path: Path) -> dict[str, str]:
    """Load simple KEY=VALUE pairs from a .env file without overriding os.environ."""
    loaded: dict[str, str] = {}
    if not path.is_file():
        return loaded
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        loaded[key] = value
        os.environ.setdefault(key, value)
    return loaded


def resolve_cdp_port(cli_port: int | None) -> int:
    """Resolve CDP port from CLI arg, IG_CDP_PORT / CDP_PORT env var, or CDP_PORT_DEFAULT."""
    if cli_port is not None:
        port = cli_port
    else:
        raw = (
            os.environ.get("IG_CDP_PORT", "").strip()
            or os.environ.get("CDP_PORT", "").strip()
        )
        if raw:
            try:
                port = int(raw)
            except ValueError as err:
                raise ValueError(
                    f"Invalid IG_CDP_PORT={raw!r}; expected integer."
                ) from err
        else:
            port = CDP_PORT_DEFAULT
    if not (1 <= port <= 65535):
        raise ValueError(f"CDP port must be between 1 and 65535 (got {port}).")
    return port


def send_discord(webhook_url: str | None, message: str, dry_run: bool = False) -> bool:
    """Post a message to a Discord webhook. Returns True on success."""
    if dry_run:
        log.info("[dry-run] Would notify Discord: %s", message)
        return True
    if not webhook_url or not webhook_url.strip():
        log.info("Discord webhook not configured; skipping notification.")
        return False
    payload = json.dumps({"content": message}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "ig-select-auto/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = 200 <= resp.status < 300
            if not ok:
                log.warning("Discord webhook returned HTTP %s", resp.status)
            return ok
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        log.warning("Discord webhook failed: %s", err)
        return False


def cdp_ready(host: str, port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://{host}:{port}/json/version", timeout=1.5
        ) as resp:
            return resp.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def close_launched_chrome(chrome_proc: subprocess.Popen[bytes] | None) -> None:
    """Terminate a Chrome process group launched by this script."""
    if chrome_proc is None:
        return
    if chrome_proc.poll() is not None:
        return
    log.info("Closing launched Chrome (pid=%d)...", chrome_proc.pid)
    try:
        if hasattr(os, "killpg"):
            os.killpg(chrome_proc.pid, signal.SIGTERM)
        else:
            chrome_proc.terminate()
    except (ProcessLookupError, OSError):
        return
    try:
        chrome_proc.wait(timeout=5.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if hasattr(os, "killpg"):
            os.killpg(chrome_proc.pid, signal.SIGKILL)
        else:
            chrome_proc.kill()
        chrome_proc.wait(timeout=2.0)
    except (ProcessLookupError, OSError, subprocess.TimeoutExpired):
        pass


def ensure_chrome(
    chrome_bin: str, profile_dir: Path, host: str, port: int
) -> tuple[str, subprocess.Popen[bytes] | None]:
    """Return (cdp_url, chrome_proc), launching visible Chrome if not already listening."""
    cdp_url = f"http://{host}:{port}"
    if cdp_ready(host, port):
        log.info("Attaching to existing Chrome at %s", cdp_url)
        return cdp_url, None

    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        chrome_bin,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={port}",
        f"--remote-debugging-address={host}",
        "--enable-unsafe-extension-debugging",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    log.info("Launching Chrome visibly on port %d with profile %s", port, profile_dir)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if cdp_ready(host, port):
            return cdp_url, proc
        time.sleep(0.25)
    close_launched_chrome(proc)
    raise RuntimeError(f"Chrome did not open CDP port at {cdp_url} within 20s")


def restore_default_download_behavior(browser: Any) -> Any:
    """Restore Chrome's native download folder and filename handling after CDP attach."""
    cdp = browser.new_browser_cdp_session()
    cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
    return cdp


def maybe_load_extension(browser: Any, ext_dir: Path | None) -> None:
    """Load unpacked media-downloader extension if ext_dir has manifest.json."""
    if ext_dir is None or not (ext_dir / "manifest.json").is_file():
        log.info(
            "Skipping unpacked extension load (assuming extension is installed in profile)."
        )
        return
    try:
        cdp = browser.new_browser_cdp_session()
        result = cdp.send("Extensions.loadUnpacked", {"path": str(ext_dir)})
        log.info("Loaded unpacked extension id=%s", result.get("id"))
    except Exception as err:  # noqa: BLE001
        log.info("Unpacked extension load note (may already be loaded): %s", err)


def check_media_downloader_extension_entries(
    extensions: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Verify Media Downloader is present and enabled in chrome://extensions entries."""
    disabled_match: dict[str, Any] | None = None
    for item in extensions:
        name = str(item.get("name", ""))
        lower_name = name.lower()
        if "media downloader" not in lower_name and "mediadownloader" not in lower_name:
            continue
        state = str(item.get("state", "")).upper()
        ext_id = str(item.get("id", "?"))
        if state == "ENABLED":
            return (
                True,
                f"Verified Media Downloader extension is enabled ({name}, id={ext_id}).",
            )
        disabled_match = {"name": name, "id": ext_id, "state": state or "UNKNOWN"}

    if disabled_match is not None:
        return (
            False,
            (
                f"Media Downloader extension ({disabled_match['name']}, id={disabled_match['id']}) "
                f"is installed but not enabled (state={disabled_match['state']}). "
                "Enable it in chrome://extensions and retry."
            ),
        )
    return (
        False,
        (
            "Media Downloader Chrome extension is not installed or loaded in this Chrome profile. "
            "Install it in chrome://extensions (Load unpacked) or set EXTENSION_DIR in .env, then retry."
        ),
    )


def verify_media_downloader_extension(context: Any) -> tuple[bool, str]:
    """Query chrome://extensions via a temporary tab to verify Media Downloader is enabled."""
    from playwright.sync_api import Error as PlaywrightError

    ext_page = None
    try:
        ext_page = context.new_page()
        ext_page.goto(
            "chrome://extensions", wait_until="domcontentloaded", timeout=10000
        )
        items = ext_page.evaluate(
            """async () => {
                if (!globalThis.chrome?.developerPrivate?.getExtensionsInfo) {
                    return null;
                }
                const res = chrome.developerPrivate.getExtensionsInfo();
                const list = res && typeof res.then === "function"
                    ? await res
                    : await new Promise((resolve) =>
                        chrome.developerPrivate.getExtensionsInfo(resolve)
                      );
                return (list || []).map((x) => ({
                    id: String(x.id || ""),
                    name: String(x.name || ""),
                    state: String(x.state || ""),
                }));
            }"""
        )
    except (PlaywrightError, OSError, RuntimeError) as err:
        return (
            False,
            f"Failed to verify Media Downloader extension via chrome://extensions: {err}",
        )
    finally:
        if ext_page is not None:
            try:
                ext_page.close()
            except PlaywrightError:
                pass

    if not isinstance(items, list):
        return (
            False,
            "Could not query chrome://extensions to verify Media Downloader extension.",
        )
    return check_media_downloader_extension_entries(items)


def install_toast_observer(page: Any) -> None:
    """Install a lightweight page-side observer that tracks every Media Downloader toast update."""
    page.evaluate(
        """() => {
            if (window.__mdToastObserverInstalled) return;
            window.__mdToastObserverInstalled = true;
            window.__mdToastSeq = 0;
            window.__mdToastLast = { seq: 0, text: "", bg: "", opacity: "0" };

            function findToastEl() {
                for (const el of document.querySelectorAll("body > div")) {
                    const st = getComputedStyle(el);
                    if (st.position === "fixed" && st.zIndex === "2147483000") {
                        return el;
                    }
                }
                return null;
            }

            let lastSig = "";
            function capture() {
                const el = findToastEl();
                if (!el) return;
                const st = getComputedStyle(el);
                const text = (el.textContent || "").trim();
                const bg = st.backgroundColor || "";
                const opacity = el.style.opacity || st.opacity || "0";
                const sig = `${text}|${bg}|${opacity}`;
                if (opacity === "1" && text && sig !== lastSig) {
                    window.__mdToastSeq += 1;
                    window.__mdToastLast = {
                        seq: window.__mdToastSeq,
                        text,
                        bg,
                        opacity,
                    };
                }
                lastSig = sig;
            }

            const obs = new MutationObserver(capture);
            obs.observe(document.body, {
                childList: true,
                subtree: true,
                characterData: true,
                attributes: true,
                attributeFilter: ["style"],
            });
            capture();
        }"""
    )


def read_toast(page: Any) -> ToastState:
    """Read the latest Media Downloader toast recorded by the observer (or DOM fallback)."""
    raw = page.evaluate(
        """() => {
            if (window.__mdToastLast && window.__mdToastLast.seq > 0) {
                return window.__mdToastLast;
            }
            for (const el of document.querySelectorAll("body > div")) {
                const st = getComputedStyle(el);
                if (st.position === "fixed" && st.zIndex === "2147483000") {
                    const text = (el.textContent || "").trim();
                    if (text) {
                        return { seq: 0, text, bg: st.backgroundColor || "", opacity: st.opacity };
                    }
                }
            }
            return null;
        }"""
    )
    if not raw:
        return ToastState("unknown", "", "", 0)
    return classify_toast(raw["text"], raw.get("bg", ""), int(raw.get("seq", 0)))


def wait_for_download_toast(
    page: Any,
    before_seq: int,
    timeout_s: float,
    poll_s: float = 0.25,
) -> tuple[ToastState | None, int | None]:
    """Wait for a new terminal Media Downloader toast (date_set, warning, or error)."""
    deadline = time.monotonic() + timeout_s
    progress_expected: int | None = None
    while time.monotonic() < deadline:
        state = read_toast(page)
        if state.seq > before_seq:
            if state.kind == "progress":
                parsed_expected = parse_progress_expected(state.text)
                if parsed_expected is not None:
                    progress_expected = parsed_expected
            elif state.kind in ("date_set", "warning", "error"):
                return state, progress_expected
        time.sleep(poll_s)
    return None, progress_expected


SELECTOR_OVERLAY_JS = r"""
(() => {
  if (window.__igSelectOverlayInstalled) {
    if (window.__igSelectRender) window.__igSelectRender();
    return;
  }
  window.__igSelectOverlayInstalled = true;

  const STYLE_ID = "ig-select-overlay-style";
  const HUD_ID = "ig-select-hud";
  const BTN_CLASS = "ig-select-tile-btn";
  const POST_RE = /\/(p|reel|tv)\/([^/?#]+)/i;

  const state = {
    active: true,
    queued: [],
    done: [],
    listName: "",
    canDownload: true,
    clearArmedUntil: 0,
  };

  function parseHref(href) {
    if (!href) return null;
    try {
      const u = new URL(href, location.origin);
      const m = u.pathname.match(POST_RE);
      if (!m) return null;
      const kind = m[1].toLowerCase();
      const code = m[2];
      return { kind, code, url: `https://www.instagram.com/${kind}/${code}/` };
    } catch {
      return null;
    }
  }

  function ensureStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = `
      .${BTN_CLASS} {
        position: absolute !important;
        top: 8px !important;
        left: 8px !important;
        z-index: 25 !important;
        min-width: 34px;
        height: 34px;
        padding: 0 8px;
        border-radius: 999px;
        border: 2px solid rgba(255, 255, 255, 0.92);
        background: rgba(15, 23, 42, 0.78);
        color: #ffffff;
        font: 700 17px/1 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        gap: 4px;
        cursor: pointer;
        box-shadow: 0 2px 10px rgba(0, 0, 0, 0.45);
        transition: transform 0.12s ease, background 0.12s ease, border-color 0.12s ease;
        user-select: none;
      }
      .${BTN_CLASS}:hover {
        transform: scale(1.08);
      }
      .${BTN_CLASS}[data-state="queued"] {
        background: #16a34a;
        border-color: #dcfce7;
        font-size: 13px;
      }
      .${BTN_CLASS}[data-state="done"] {
        background: #475569;
        border-color: #cbd5e1;
        font-size: 12px;
      }
      a[data-ig-select-state="queued"] {
        outline: 3px solid #22c55e !important;
        outline-offset: -3px !important;
      }
      a[data-ig-select-state="done"] {
        outline: 3px solid #64748b !important;
        outline-offset: -3px !important;
      }
      #${HUD_ID} {
        position: fixed;
        left: 20px;
        bottom: 20px;
        z-index: 2147482900;
        display: flex;
        align-items: center;
        flex-wrap: wrap;
        gap: 8px;
        max-width: calc(100vw - 380px);
        padding: 10px 14px;
        border-radius: 12px;
        background: rgba(15, 23, 42, 0.94);
        border: 1px solid rgba(148, 163, 184, 0.35);
        box-shadow: 0 8px 28px rgba(0, 0, 0, 0.45);
        color: #f8fafc;
        font: 500 13px/1.3 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      }
      #${HUD_ID} .ig-sel-count {
        font-weight: 700;
        color: #86efac;
      }
      #${HUD_ID} .ig-sel-meta {
        color: #cbd5e1;
        font-size: 12px;
      }
      #${HUD_ID} button {
        border: 1px solid rgba(255, 255, 255, 0.2);
        border-radius: 8px;
        padding: 6px 11px;
        font: 600 12px/1 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        cursor: pointer;
        color: #fff;
        background: rgba(51, 65, 85, 0.95);
        transition: opacity 0.12s ease, background 0.12s ease;
      }
      #${HUD_ID} button:hover:not(:disabled) {
        filter: brightness(1.12);
      }
      #${HUD_ID} button:disabled {
        opacity: 0.45;
        cursor: not-allowed;
      }
      #${HUD_ID} button.ig-sel-primary {
        background: #16a34a;
        border-color: #4ade80;
      }
      #${HUD_ID} button.ig-sel-current-queued {
        background: #15803d;
        border-color: #86efac;
      }
      #${HUD_ID} button.ig-sel-danger {
        background: #b91c1c;
        border-color: #fca5a5;
      }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  function applyState(next) {
    if (!next || typeof next !== "object") return;
    if (Array.isArray(next.queued)) state.queued = next.queued;
    if (Array.isArray(next.done)) state.done = next.done;
    if (typeof next.listName === "string") state.listName = next.listName;
    if (typeof next.canDownload === "boolean") state.canDownload = next.canDownload;
    if (typeof next.active === "boolean") state.active = next.active;
    window.__igSelectSynced = true;
    renderAll();
  }

  async function onToggleUrl(url) {
    if (typeof window.__igSelectToggle !== "function") return;
    try {
      const updated = await window.__igSelectToggle(url);
      applyState(updated);
    } catch (err) {
      console.warn("[ig-select] toggle failed", err);
    }
  }

  async function onAction(action) {
    if (typeof window.__igSelectAction !== "function") return;
    try {
      const updated = await window.__igSelectAction(action);
      if (updated) applyState(updated);
    } catch (err) {
      console.warn("[ig-select] action failed", err);
    }
  }

  function styleTileButton(btn, link, code) {
    const idx = state.queued.indexOf(code);
    const isDone = state.done.includes(code);
    if (idx !== -1) {
      btn.dataset.state = "queued";
      link.dataset.igSelectState = "queued";
      btn.textContent = `✓ #${idx + 1}`;
      btn.title = "Added to list (click to remove)";
    } else if (isDone) {
      btn.dataset.state = "done";
      link.dataset.igSelectState = "done";
      btn.textContent = "✓ Done";
      btn.title = "Already downloaded (click to re-queue)";
    } else {
      btn.dataset.state = "idle";
      delete link.dataset.igSelectState;
      btn.textContent = "+";
      btn.title = "Add post/reel to download list";
    }
  }

  function injectTileButtons() {
    if (!state.active) return;
    for (const a of document.querySelectorAll('a[href*="/p/"], a[href*="/reel/"]')) {
      if (a.closest('[role="dialog"]')) continue;
      const rect = a.getBoundingClientRect();
      if (rect.width < 100 || rect.height < 100) continue;
      const parsed = parseHref(a.getAttribute("href") || a.href);
      if (!parsed) continue;
      if (getComputedStyle(a).position === "static") a.style.position = "relative";

      let btn = a.querySelector(`:scope > .${BTN_CLASS}`);
      if (!btn) {
        btn = document.createElement("button");
        btn.type = "button";
        btn.className = BTN_CLASS;
        btn.dataset.code = parsed.code;
        btn.dataset.url = parsed.url;
        for (const ev of ["pointerdown", "mousedown", "pointerup", "mouseup", "touchstart"]) {
          btn.addEventListener(ev, (e) => e.stopPropagation());
        }
        btn.addEventListener("click", (e) => {
          e.preventDefault();
          e.stopPropagation();
          onToggleUrl(btn.dataset.url);
        });
        a.appendChild(btn);
      } else {
        btn.dataset.code = parsed.code;
        btn.dataset.url = parsed.url;
      }
      styleTileButton(btn, a, parsed.code);
    }
  }

  function renderHud() {
    let hud = document.getElementById(HUD_ID);
    if (!state.active) {
      if (hud) hud.remove();
      return;
    }
    if (!hud) {
      hud = document.createElement("div");
      hud.id = HUD_ID;
      document.body.appendChild(hud);
    }
    const pendingCount = state.queued.length;
    const currentPost = parseHref(location.href);
    const currentQueued = currentPost && state.queued.includes(currentPost.code);
    const clearArmed = Date.now() < state.clearArmedUntil;

    hud.innerHTML = "";

    const countEl = document.createElement("span");
    countEl.className = "ig-sel-count";
    countEl.textContent = `Queued: ${pendingCount}`;
    hud.appendChild(countEl);

    if (state.done.length > 0) {
      const doneEl = document.createElement("span");
      doneEl.className = "ig-sel-meta";
      doneEl.textContent = `(${state.done.length} done)`;
      hud.appendChild(doneEl);
    }

    if (state.listName) {
      const fileEl = document.createElement("span");
      fileEl.className = "ig-sel-meta";
      fileEl.textContent = `• ${state.listName}`;
      hud.appendChild(fileEl);
    }

    if (currentPost) {
      const curBtn = document.createElement("button");
      curBtn.type = "button";
      curBtn.className = currentQueued ? "ig-sel-current-queued" : "";
      curBtn.textContent = currentQueued ? "✓ Current Post Added" : "+ Add Current Post";
      curBtn.addEventListener("click", () => onToggleUrl(currentPost.url));
      hud.appendChild(curBtn);
    }

    if (state.canDownload) {
      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "ig-sel-primary";
      dlBtn.disabled = pendingCount === 0;
      dlBtn.textContent = pendingCount > 0 ? `Start Download (${pendingCount})` : "Start Download";
      dlBtn.addEventListener("click", () => onAction("start_download"));
      hud.appendChild(dlBtn);
    }

    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.textContent = "Save & Done";
    saveBtn.addEventListener("click", () => onAction("save_close"));
    hud.appendChild(saveBtn);

    const clearBtn = document.createElement("button");
    clearBtn.type = "button";
    clearBtn.disabled = pendingCount === 0;
    if (clearArmed) {
      clearBtn.className = "ig-sel-danger";
      clearBtn.textContent = "Confirm Clear?";
    } else {
      clearBtn.textContent = "Clear Queued";
    }
    clearBtn.addEventListener("click", () => {
      if (Date.now() < state.clearArmedUntil) {
        state.clearArmedUntil = 0;
        onAction("clear");
      } else {
        state.clearArmedUntil = Date.now() + 3500;
        renderHud();
        setTimeout(() => renderHud(), 3600);
      }
    });
    hud.appendChild(clearBtn);
  }

  function teardown() {
    state.active = false;
    window.__igSelectOverlayInstalled = false;
    window.__igSelectSynced = false;
    document.querySelectorAll(`.${BTN_CLASS}`).forEach((el) => el.remove());
    document.querySelectorAll("a[data-ig-select-state]").forEach((el) => {
      delete el.dataset.igSelectState;
    });
    const hud = document.getElementById(HUD_ID);
    if (hud) hud.remove();
  }

  function renderAll() {
    if (!state.active) {
      teardown();
      return;
    }
    ensureStyles();
    injectTileButtons();
    renderHud();
  }

  window.__igSelectSync = applyState;
  window.__igSelectRender = renderAll;
  window.__igSelectTeardown = teardown;

  let queuedRender = 0;
  let lastHref = location.href;
  const obs = new MutationObserver(() => {
    if (!state.active) return;
    if (!queuedRender) {
      queuedRender = setTimeout(() => {
        queuedRender = 0;
        renderAll();
      }, 120);
    }
  });

  function startObserver() {
    if (!document.body) {
      setTimeout(startObserver, 100);
      return;
    }
    obs.observe(document.body, { childList: true, subtree: true });
    renderAll();
    setInterval(() => {
      if (!state.active) return;
      if (location.href !== lastHref) {
        lastHref = location.href;
        renderAll();
      }
    }, 400);
  }

  startObserver();
})();
"""


def click_post_page_download(
    page: Any, timeout_s: float = 15.0, *, expected_code: str | None = None
) -> bool:
    """Wait for Media Downloader's post/reel action-bar button and click it."""
    from playwright.sync_api import Error as PlaywrightError

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            clicked = page.evaluate(
                r"""expected => {
                    const buttons = [...document.querySelectorAll('.md-download-btn[data-md-kind="post"]')];
                    const visible = buttons.filter(b => {
                        const r = b.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < window.innerHeight;
                    });
                    let target = visible[0] || buttons[0];
                    if (expected) {
                        const code = path => path?.match(/\/(?:p|reels?)\/([^/?#]+)/)?.[1];
                        if (code(location.pathname) !== expected) return false;
                        const candidates = buttons.filter(button => button.getClientRects().length).map(button => {
                            button.dispatchEvent(new CustomEvent("md:resolve", {bubbles: true}));
                            const data = button.getAttribute("data-md-media");
                            button.removeAttribute("data-md-media");
                            const link = button.closest("article")?.querySelector("time")?.closest("a");
                            return {button, id: (data && JSON.parse(data).code) || code(link?.pathname)};
                        });
                        target = candidates.find(item => item.id === expected)?.button;
                        if (!target && candidates.length === 1 && !candidates[0].id) target = candidates[0].button;
                    }
                    if (!target || target.disabled || target.dataset.busy) return false;
                    target.scrollIntoView({ block: "center", inline: "nearest" });
                    target.click();
                    return true;
                }""",
                expected_code,
            )
            if clicked:
                return True
        except PlaywrightError:
            log.debug("Waiting for post download button", exc_info=True)
        time.sleep(0.25)
    return False


def read_control_action(control_file: Path | None) -> str:
    """Read and clear a pending TUI control action ('start_download', 'pause', 'save_close')."""
    if control_file is None or not control_file.is_file():
        return ""
    try:
        data = json.loads(control_file.read_text(encoding="utf-8"))
        action = str(data.get("action", "")).strip() if isinstance(data, dict) else ""
    except (OSError, json.JSONDecodeError):
        return ""
    try:
        control_file.unlink(missing_ok=True)
    except OSError:
        pass
    return action


def sleep_interruptible(
    seconds: float, stop_check: Callable[[], bool] | None = None
) -> bool:
    """Sleep in 1-second slices so Ctrl+C or pause requests interrupt promptly."""
    end = time.monotonic() + seconds
    while True:
        if stop_check is not None and stop_check():
            return True
        remaining = end - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(1.0, remaining))


def _partition_items(
    items: list[SelectedPost],
) -> tuple[list[SelectedPost], list[SelectedPost]]:
    pending = [it for it in items if it.status not in ("completed", "warning")]
    done = [it for it in items if it.status in ("completed", "warning")]
    return pending, done


def run_automation(args: argparse.Namespace) -> int:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    load_dotenv(args.env_file)
    webhook_url = (
        args.webhook_url
        if args.webhook_url is not None
        else (
            os.environ.get("IG_DISCORD_WEBHOOK_URL", "").strip()
            or os.environ.get("DISCORD_WEBHOOK_URL", "")
        )
    ).strip() or None

    def notify(msg: str) -> None:
        send_discord(webhook_url, msg, dry_run=args.dry_run)

    try:
        choose_batch_delay_minutes(args.delay_min, args.delay_max)
        choose_item_delay_seconds(args.item_delay_min, args.item_delay_max)
        if args.batch_size <= 0:
            raise ValueError(f"--batch-size must be >= 1 (got {args.batch_size}).")
        cdp_port = resolve_cdp_port(args.cdp_port)
    except ValueError as err:
        log.error("%s", err)
        return 2

    env_url = os.environ.get("IG_URL", "").strip() or os.environ.get("URL", "").strip()
    raw_url = (args.url or env_url).strip()
    target_url = normalize_target_url(raw_url) if raw_url else ""

    if args.list_file is not None:
        list_file = args.list_file.expanduser()
    else:
        list_file = default_list_path_for(DEFAULT_LISTS_DIR, target_url)

    if args.mode == "download" and not list_file.is_file():
        msg = f"List file does not exist: {list_file}"
        log.error(msg)
        return 2

    env_profile = (
        os.environ.get("IG_CHROME_PROFILE_DIR", "").strip()
        or os.environ.get("CHROME_PROFILE_DIR", "").strip()
    )
    profile_dir = (
        args.profile_dir
        if args.profile_dir is not None
        else Path(env_profile).expanduser()
        if env_profile
        else DEFAULT_PROFILE_DIR
    )

    try:
        cdp_url, chrome_proc = ensure_chrome(
            args.chrome_bin, profile_dir, args.cdp_host, cdp_port
        )
    except (OSError, RuntimeError) as err:
        msg = f"Failed to start Chrome: {err}"
        log.error(msg)
        notify(f"❌ {msg}")
        return 2

    keep_chrome_open = bool(args.keep_chrome_open)
    interrupt_state = {"note": "Interrupted by user (Ctrl+C)."}
    prev_term_handler = None
    if hasattr(signal, "SIGTERM"):

        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            interrupt_state["note"] = "Terminated by signal (SIGTERM)."
            raise KeyboardInterrupt

        prev_term_handler = signal.signal(signal.SIGTERM, _handle_sigterm)

    pause_state = {"requested": False}
    prev_usr1_handler = None
    if hasattr(signal, "SIGUSR1"):

        def _handle_pause_signal(_signum: int, _frame: Any) -> None:
            if not pause_state["requested"]:
                pause_state["requested"] = True
                log.info(
                    "Pause requested — will stop cleanly after finishing the current batch."
                )

        prev_usr1_handler = signal.signal(signal.SIGUSR1, _handle_pause_signal)

    select_signal = {"action": ""}
    prev_usr2_handler = None
    if hasattr(signal, "SIGUSR2"):

        def _handle_start_download_signal(_signum: int, _frame: Any) -> None:
            select_signal["action"] = "start_download"
            log.info("Received start-download signal from TUI.")

        prev_usr2_handler = signal.signal(signal.SIGUSR2, _handle_start_download_signal)

    control_file: Path | None = args.control_file
    if control_file is not None:
        try:
            control_file.unlink(missing_ok=True)
        except OSError:
            pass

    def poll_control_file() -> None:
        action = read_control_action(control_file)
        if not action:
            return
        if action in ("start_download", "save_close"):
            select_signal["action"] = action
            log.info("Received %s command via control file.", action)
        elif action == "pause" and not pause_state["requested"]:
            pause_state["requested"] = True
            log.info(
                "Pause requested via control file — will stop cleanly after finishing the current batch."
            )

    started_at = time.monotonic()
    if args.fresh and not args.dry_run and list_file.is_file():
        doc = reset_list_progress(list_file)
    else:
        doc = load_list_doc(list_file, target_url=target_url)

    batches_completed = int(doc.get("batches_completed", 0))
    saved_posts = int(doc.get("saved_posts", 0))
    total_saved_media = int(doc.get("total_saved_media", 0))
    total_expected_media = int(doc.get("total_expected_media", 0))
    records: list[dict[str, Any]] = list(doc.get("records", []))
    warnings: list[str] = list(doc.get("warnings", []))
    errors: list[str] = list(doc.get("errors", []))
    mismatches: list[str] = list(doc.get("mismatches", []))

    initial_items = load_list_file(list_file)
    initial_pending, initial_done = _partition_items(initial_items)
    if initial_done and args.mode == "download":
        records.append(
            {
                "kind": "resume_marker",
                "resumed_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "skipped_count": len(initial_done),
            }
        )

    def persist_list_state(
        status: str,
        *,
        item_update: dict[str, Any] | None = None,
    ) -> None:
        if args.dry_run:
            return
        cur_doc = load_list_doc(list_file, target_url=target_url)
        if item_update is not None:
            code = item_update["code"]
            for entry in cur_doc.get("items", []):
                if entry["code"] == code:
                    entry.update(item_update)
                    break
        cur_doc["status"] = status
        cur_doc["batches_completed"] = batches_completed
        cur_doc["saved_posts"] = saved_posts
        cur_doc["total_saved_media"] = total_saved_media
        cur_doc["total_expected_media"] = total_expected_media
        cur_doc["warnings"] = warnings
        cur_doc["errors"] = errors
        cur_doc["mismatches"] = mismatches
        cur_doc["records"] = records
        save_list_doc(list_file, cur_doc)

    summary_state = {"finalized": False}

    def flush_summary(
        status: str,
        *,
        total_queued: int = 0,
        pending_count: int = 0,
        total_batches: int = 0,
        note: str = "",
    ) -> None:
        if status not in ("selecting", "running"):
            summary_state["finalized"] = True
        write_select_summary(
            args.summary_file,
            status=status,
            target_url=target_url,
            list_file=list_file,
            total_queued=total_queued,
            pending_count=pending_count,
            batches_completed=batches_completed,
            total_batches=total_batches,
            saved_posts=saved_posts,
            total_saved_media=total_saved_media,
            total_expected_media=total_expected_media,
            warnings_count=len(warnings),
            errors_count=len(errors),
            mismatches_count=len(mismatches),
            records=records,
            note=note,
            elapsed_seconds=int(time.monotonic() - started_at),
        )

    flush_summary(
        "selecting" if args.mode in ("select", "select-and-download") else "running",
        total_queued=len(initial_items),
        pending_count=len(initial_pending),
        total_batches=len(chunk_items(initial_pending, args.batch_size)),
    )

    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.connect_over_cdp(cdp_url)
                context = (
                    browser.contexts[0] if browser.contexts else browser.new_context()
                )
                _download_cdp = restore_default_download_behavior(browser)
                env_ext = os.environ.get("EXTENSION_DIR", "").strip()
                ext_dir = (
                    None
                    if args.no_load_extension
                    else (
                        args.extension_dir
                        if args.extension_dir is not None
                        else Path(env_ext).expanduser()
                        if env_ext
                        else find_default_extension_dir()
                    )
                )
                maybe_load_extension(browser, ext_dir)
                page = context.pages[0] if context.pages else context.new_page()

                def _on_console(msg: Any) -> None:
                    try:
                        text = msg.text
                        browser_log.info("[console.%s] %s", msg.type, text)
                        if "[mediadownloader]" in text:
                            log.info("[browser] %s", text)
                    except PlaywrightError:
                        log.debug("Failed to capture console message", exc_info=True)

                def _on_weberror(err: Any) -> None:
                    browser_log.error("[pageerror] %s", err.error)

                context.on("console", _on_console)
                context.on("weberror", _on_weberror)
            except (PlaywrightError, OSError, RuntimeError) as err:
                msg = f"Failed to connect to Chrome on port {cdp_port}: {err}"
                log.error(msg)
                notify(
                    f"❌ Instagram selective downloader failed before starting: {msg}"
                )
                return 2

            ext_ok, ext_msg = verify_media_downloader_extension(context)
            if not ext_ok:
                flush_summary("error", note=ext_msg)
                log.error(ext_msg)
                notify(f"❌ {ext_msg}")
                return 2
            log.info(ext_msg)

            # -------------------------------------------------- Step 1: Select
            if args.mode in ("select", "select-and-download"):
                open_url = target_url or "https://www.instagram.com/"
                if not list_file.exists():
                    save_list_doc(list_file, _empty_list_doc(target_url=target_url))

                can_download = args.mode == "select-and-download"

                def _build_overlay_state(active: bool = True) -> dict[str, Any]:
                    items = load_list_file(list_file)
                    pending, done = _partition_items(items)
                    return {
                        "active": active,
                        "queued": [it.code for it in pending],
                        "done": [it.code for it in done],
                        "listName": list_file.name,
                        "canDownload": can_download,
                    }

                def _on_toggle(url: str) -> dict[str, Any]:
                    added, updated = toggle_url_in_list_file(
                        list_file, url, target_url=target_url
                    )
                    pending, _done = _partition_items(updated)
                    verb = "Added" if added else "Removed"
                    log.info("%s %s (pending: %d)", verb, url, len(pending))
                    flush_summary(
                        "selecting",
                        total_queued=len(updated),
                        pending_count=len(pending),
                        total_batches=len(chunk_items(pending, args.batch_size)),
                        note=f"Selecting in Chrome — click + on tiles to queue ({list_file.name}).",
                    )
                    return _build_overlay_state(active=True)

                def _on_action(action: str) -> dict[str, Any]:
                    if action == "clear":
                        remaining = clear_pending_in_list_file(list_file)
                        pending, _done = _partition_items(remaining)
                        log.info("Cleared pending URLs in %s", list_file)
                        flush_summary(
                            "selecting",
                            total_queued=len(remaining),
                            pending_count=len(pending),
                            total_batches=0,
                            note="Pending queue cleared. Click + on tiles to add posts/reels.",
                        )
                        return _build_overlay_state(active=True)
                    if action in ("start_download", "save_close"):
                        select_signal["action"] = action
                        log.info(
                            "Selection phase finished via Chrome HUD (%s).", action
                        )
                    return _build_overlay_state(
                        active=action not in ("start_download", "save_close")
                    )

                page.expose_function("__igSelectToggle", _on_toggle)
                page.expose_function("__igSelectAction", _on_action)

                overlay_sync_state = {"needed": True}

                def _on_domcontentloaded(_frame: Any = None) -> None:
                    overlay_sync_state["needed"] = True

                def _inject_and_sync_overlay() -> None:
                    try:
                        if page.is_closed():
                            return
                        page.evaluate(SELECTOR_OVERLAY_JS)
                        page.evaluate(
                            "(s) => window.__igSelectSync && window.__igSelectSync(s)",
                            _build_overlay_state(True),
                        )
                        overlay_sync_state["needed"] = False
                    except PlaywrightError:
                        pass

                page.on("domcontentloaded", _on_domcontentloaded)
                try:
                    log.info(
                        "Opening %s for visual selection (list: %s)",
                        open_url,
                        list_file,
                    )
                    try:
                        page.goto(
                            open_url, wait_until="domcontentloaded", timeout=30000
                        )
                    except (PlaywrightTimeoutError, PlaywrightError) as err:
                        msg = f"Failed to load {open_url}: {err}"
                        log.error(msg)
                        flush_summary("error", note=msg)
                        return 1

                    _inject_and_sync_overlay()

                    items_now = load_list_file(list_file)
                    pending_now, _done_now = _partition_items(items_now)
                    flush_summary(
                        "selecting",
                        total_queued=len(items_now),
                        pending_count=len(pending_now),
                        total_batches=len(chunk_items(pending_now, args.batch_size)),
                        note="Selecting in Chrome — click + on tiles, then Start Download or Save & Done.",
                    )

                    last_mtime = (
                        list_file.stat().st_mtime if list_file.is_file() else 0.0
                    )
                    while not select_signal["action"]:
                        poll_control_file()
                        if select_signal["action"]:
                            break
                        if page.is_closed():
                            log.info("Browser page was closed during selection.")
                            select_signal["action"] = "save_close"
                            break
                        try:
                            page.wait_for_timeout(350)
                        except PlaywrightError:
                            log.info("Browser connection ended during selection.")
                            select_signal["action"] = "save_close"
                            break

                        poll_control_file()
                        if select_signal["action"]:
                            break

                        try:
                            cur_mtime = (
                                list_file.stat().st_mtime
                                if list_file.is_file()
                                else 0.0
                            )
                        except OSError:
                            cur_mtime = last_mtime
                        if cur_mtime != last_mtime:
                            last_mtime = cur_mtime
                            items_now = load_list_file(list_file)
                            pending_now, _done_now = _partition_items(items_now)
                            flush_summary(
                                "selecting",
                                total_queued=len(items_now),
                                pending_count=len(pending_now),
                                total_batches=len(
                                    chunk_items(pending_now, args.batch_size)
                                ),
                                note=f"Reloaded {list_file.name} ({len(pending_now)} pending).",
                            )
                            _inject_and_sync_overlay()
                        else:
                            try:
                                synced = page.evaluate(
                                    "() => Boolean(window.__igSelectOverlayInstalled && window.__igSelectSynced)"
                                )
                                if overlay_sync_state["needed"] or not synced:
                                    _inject_and_sync_overlay()
                            except PlaywrightError:
                                pass
                finally:
                    try:
                        page.remove_listener("domcontentloaded", _on_domcontentloaded)
                    except PlaywrightError:
                        pass
                    try:
                        if not page.is_closed():
                            page.evaluate(
                                "() => window.__igSelectTeardown && window.__igSelectTeardown()"
                            )
                    except PlaywrightError:
                        pass

                if args.mode == "select" or select_signal["action"] != "start_download":
                    final_items = load_list_file(list_file)
                    final_pending, _final_done = _partition_items(final_items)
                    note = (
                        f"Saved {len(final_items)} URL(s) to {list_file} "
                        f"({len(final_pending)} pending download)."
                    )
                    flush_summary(
                        "saved",
                        total_queued=len(final_items),
                        pending_count=len(final_pending),
                        total_batches=len(chunk_items(final_pending, args.batch_size)),
                        note=note,
                    )
                    log.info(note)
                    return 0

            # ------------------------------------------------ Step 2: Download
            all_items = load_list_file(list_file)
            pending_items, done_items = _partition_items(all_items)
            if not all_items:
                msg = f"No post/reel URLs found in {list_file}."
                flush_summary("completed", total_queued=0, pending_count=0, note=msg)
                log.info(msg)
                return 0
            if not pending_items:
                msg = (
                    f"All {len(all_items)} URL(s) in {list_file.name} are already downloaded "
                    "(use --fresh to re-download)."
                )
                flush_summary(
                    "completed",
                    total_queued=len(all_items),
                    pending_count=0,
                    note=msg,
                )
                log.info(msg)
                return 0

            if done_items and args.mode == "select-and-download":
                records.append(
                    {
                        "kind": "resume_marker",
                        "resumed_at": datetime.now()
                        .astimezone()
                        .strftime("%Y-%m-%d %H:%M:%S"),
                        "skipped_count": len(done_items),
                    }
                )

            batches = chunk_items(pending_items, args.batch_size)
            total_batches_run = len(batches)
            log.info(
                "Starting download of %d pending post(s)/reel(s) across %d batch(es) of up to %d.",
                len(pending_items),
                total_batches_run,
                args.batch_size,
            )
            flush_summary(
                "running",
                total_queued=len(all_items),
                pending_count=len(pending_items),
                total_batches=batches_completed + total_batches_run,
            )

            remaining_pending = len(pending_items)
            for batch_offset, batch in enumerate(batches, start=1):
                batch_num = batches_completed + 1
                total_batches_display = batches_completed + (
                    total_batches_run - batch_offset + 1
                )
                log.info(
                    "Batch %d: %d item(s) (%s)",
                    batch_num,
                    len(batch),
                    ", ".join(it.code for it in batch),
                )

                for item_idx, item in enumerate(batch, start=1):
                    item_tag = "RETRY" if item.status == "error" else ""
                    tag_prefix = f"[{item_tag}] " if item_tag else ""
                    log.info(
                        "Batch %d, Item %d/%d: %s%s",
                        batch_num,
                        item_idx,
                        len(batch),
                        tag_prefix,
                        item.url,
                    )

                    if args.dry_run:
                        log.info(
                            "[dry-run] Would navigate & click download for %s", item.url
                        )
                        saved_posts += 1
                        total_saved_media += 1
                        total_expected_media += 1
                        remaining_pending = max(0, remaining_pending - 1)
                        records.append(
                            {
                                "batch": batch_num,
                                "index": item_idx,
                                "url": item.url,
                                "status": "dry-run",
                                "tag": item_tag,
                                "saved": 1,
                                "expected": 1,
                                "mismatch": False,
                                "detail": "",
                            }
                        )
                        flush_summary(
                            "running",
                            total_queued=len(all_items),
                            pending_count=remaining_pending,
                            total_batches=total_batches_display,
                        )
                        if item_idx < len(batch):
                            item_delay = choose_item_delay_seconds(
                                args.item_delay_min, args.item_delay_max
                            )
                            log.info(
                                "[dry-run] Would sleep %d second(s) before next post.",
                                item_delay,
                            )
                        continue

                    try:
                        response = page.goto(
                            item.url, wait_until="domcontentloaded", timeout=30000
                        )
                    except (PlaywrightTimeoutError, PlaywrightError) as err:
                        msg = f"Failed to load {item.url}: {err}"
                        log.error(msg)
                        errors.append(msg)
                        remaining_pending = max(0, remaining_pending - 1)
                        records.append(
                            {
                                "batch": batch_num,
                                "index": item_idx,
                                "url": item.url,
                                "status": "error",
                                "tag": item_tag,
                                "saved": 0,
                                "expected": 0,
                                "mismatch": False,
                                "detail": str(err),
                            }
                        )
                        persist_list_state(
                            "running",
                            item_update={
                                "code": item.code,
                                "status": "error",
                                "detail": str(err),
                            },
                        )
                        flush_summary(
                            "running",
                            total_queued=len(all_items),
                            pending_count=remaining_pending,
                            total_batches=total_batches_display,
                        )
                        notify(f"❌ {msg}")
                        continue

                    if response is not None and response.status >= 400:
                        msg = f"HTTP {response.status} loading {item.url}"
                        log.error(msg)
                        errors.append(msg)
                        remaining_pending = max(0, remaining_pending - 1)
                        records.append(
                            {
                                "batch": batch_num,
                                "index": item_idx,
                                "url": item.url,
                                "status": "error",
                                "tag": item_tag,
                                "saved": 0,
                                "expected": 0,
                                "mismatch": False,
                                "detail": f"HTTP {response.status}",
                            }
                        )
                        persist_list_state(
                            "running",
                            item_update={
                                "code": item.code,
                                "status": "error",
                                "detail": f"HTTP {response.status}",
                            },
                        )
                        flush_summary(
                            "running",
                            total_queued=len(all_items),
                            pending_count=remaining_pending,
                            total_batches=total_batches_display,
                        )
                        notify(f"❌ {msg}")
                        continue

                    time.sleep(2.5)

                    if LOGIN_RE.search(page.url):
                        keep_chrome_open = True
                        msg = f"Instagram redirected to login ({page.url}). Please log in manually in Chrome."
                        persist_list_state("error")
                        flush_summary(
                            "error",
                            total_queued=len(all_items),
                            pending_count=remaining_pending,
                            total_batches=total_batches_display,
                            note=msg,
                        )
                        log.error(msg)
                        notify(f"⚠️ {msg}")
                        return 2

                    page_err = read_page_error(page)
                    if page_err:
                        msg = f"Instagram error on {item.url}: {page_err}"
                        log.error(msg)
                        errors.append(msg)
                        remaining_pending = max(0, remaining_pending - 1)
                        records.append(
                            {
                                "batch": batch_num,
                                "index": item_idx,
                                "url": item.url,
                                "status": "error",
                                "tag": item_tag,
                                "saved": 0,
                                "expected": 0,
                                "mismatch": False,
                                "detail": page_err,
                            }
                        )
                        persist_list_state(
                            "running",
                            item_update={
                                "code": item.code,
                                "status": "error",
                                "detail": page_err,
                            },
                        )
                        flush_summary(
                            "running",
                            total_queued=len(all_items),
                            pending_count=remaining_pending,
                            total_batches=total_batches_display,
                        )
                        notify(f"❌ {msg}")
                        continue

                    install_toast_observer(page)
                    before_seq = read_toast(page).seq

                    if not click_post_page_download(page, timeout_s=15.0):
                        page_err = read_page_error(page)
                        extra = f" (page shows: {page_err})" if page_err else ""
                        msg = (
                            f"Download button not found on batch {batch_num}, item {item_idx} "
                            f"({item.url}){extra}. Check that Media Downloader is enabled."
                        )
                        persist_list_state("error")
                        flush_summary(
                            "error",
                            total_queued=len(all_items),
                            pending_count=remaining_pending,
                            total_batches=total_batches_display,
                            note=msg,
                        )
                        log.error(msg)
                        notify(f"⚠️ {msg}")
                        return 1

                    toast, progress_expected = wait_for_download_toast(
                        page,
                        before_seq=before_seq,
                        timeout_s=args.stuck_timeout,
                    )
                    if toast is None:
                        page_err = read_page_error(page)
                        extra = f" (page shows: {page_err})" if page_err else ""
                        msg = (
                            f"Stuck waiting {int(args.stuck_timeout)}s for download completion "
                            f"on batch {batch_num}, item {item_idx} ({item.url}){extra}."
                        )
                        persist_list_state("error")
                        flush_summary(
                            "error",
                            total_queued=len(all_items),
                            pending_count=remaining_pending,
                            total_batches=total_batches_display,
                            note=msg,
                        )
                        log.error(msg)
                        notify(f"⚠️ {msg}")
                        return 1

                    remaining_pending = max(0, remaining_pending - 1)
                    item_saved, item_expected = parse_toast_counts(
                        toast.text, toast.kind, progress_expected
                    )
                    item_mismatch = item_saved != item_expected
                    total_saved_media += item_saved
                    total_expected_media += item_expected

                    if toast.kind == "error":
                        log.error("Download error on %s: %s", item.url, toast.text)
                        errors.append(f"{item.url}: {toast.text}")
                        item_status = "error"
                        persisted_status = "error"
                        item_detail = toast.text
                        notify(f"❌ Download failed on {item.url}: {toast.text}")
                    elif toast.kind == "warning":
                        log.warning("Download warning on %s: %s", item.url, toast.text)
                        warnings.append(f"{item.url}: {toast.text}")
                        saved_posts += 1
                        item_status = "warning"
                        persisted_status = "warning"
                        item_detail = toast.text
                        notify(f"⚠️ Downloaded with warning on {item.url}: {toast.text}")
                    else:
                        log.info("Saved %s (%s)", item.url, toast.text)
                        saved_posts += 1
                        item_status = "ok"
                        persisted_status = "completed"
                        item_detail = ""

                    if item_mismatch:
                        mismatch_msg = (
                            f"⚠️ Media count mismatch on {item.url}: "
                            f"downloaded {item_saved} of {item_expected} expected ({toast.text})"
                        )
                        mismatches.append(mismatch_msg)
                        log.warning(mismatch_msg)
                        notify(mismatch_msg)

                    records.append(
                        {
                            "batch": batch_num,
                            "index": item_idx,
                            "url": item.url,
                            "status": item_status,
                            "tag": item_tag,
                            "saved": item_saved,
                            "expected": item_expected,
                            "mismatch": item_mismatch,
                            "detail": item_detail,
                        }
                    )
                    persist_list_state(
                        "running",
                        item_update={
                            "code": item.code,
                            "status": persisted_status,
                            "downloaded_at": _now_iso(),
                            "saved": item_saved,
                            "expected": item_expected,
                            "detail": item_detail or None,
                        },
                    )
                    flush_summary(
                        "running",
                        total_queued=len(all_items),
                        pending_count=remaining_pending,
                        total_batches=total_batches_display,
                    )

                    if item_idx < len(batch):
                        item_delay = choose_item_delay_seconds(
                            args.item_delay_min, args.item_delay_max
                        )
                        if item_delay > 0:
                            log.info(
                                "Sleeping %d second(s) before next post...",
                                item_delay,
                            )
                            sleep_interruptible(item_delay)

                batches_completed += 1
                persist_list_state("running")
                flush_summary(
                    "running",
                    total_queued=len(all_items),
                    pending_count=remaining_pending,
                    total_batches=total_batches_display,
                )

                poll_control_file()
                if pause_state["requested"]:
                    pause_note = f"Paused after batch {batches_completed} ({saved_posts} downloaded)."
                    persist_list_state("paused")
                    flush_summary(
                        "paused",
                        total_queued=len(all_items),
                        pending_count=remaining_pending,
                        total_batches=total_batches_display,
                        note=pause_note,
                    )
                    msg = (
                        f"⏸️ Paused selective download ({list_file.name}) after batch {batches_completed} — "
                        f"{saved_posts} post(s), {total_saved_media} media downloaded so far."
                    )
                    log.info(msg)
                    notify(msg)
                    return 0

                if batch_offset < total_batches_run:
                    delay_min = choose_batch_delay_minutes(
                        args.delay_min, args.delay_max
                    )
                    if args.dry_run:
                        log.info(
                            "[dry-run] Would sleep %d minute(s) after batch %d before batch %d.",
                            delay_min,
                            batches_completed,
                            batches_completed + 1,
                        )
                    elif delay_min > 0:
                        log.info(
                            "Batch %d complete. Sleeping %d minute(s) before batch %d...",
                            batches_completed,
                            delay_min,
                            batches_completed + 1,
                        )

                        def _pause_requested_check() -> bool:
                            poll_control_file()
                            return pause_state["requested"]

                        paused_during_sleep = sleep_interruptible(
                            delay_min * 60,
                            stop_check=_pause_requested_check,
                        )
                        if paused_during_sleep:
                            pause_note = f"Paused after batch {batches_completed} ({saved_posts} downloaded)."
                            persist_list_state("paused")
                            flush_summary(
                                "paused",
                                total_queued=len(all_items),
                                pending_count=remaining_pending,
                                total_batches=total_batches_display,
                                note=pause_note,
                            )
                            msg = (
                                f"⏸️ Paused selective download ({list_file.name}) after batch {batches_completed} — "
                                f"{saved_posts} post(s), {total_saved_media} media downloaded so far."
                            )
                            log.info(msg)
                            notify(msg)
                            return 0

            elapsed = int(time.monotonic() - started_at)
            has_mismatch = total_saved_media != total_expected_media or bool(mismatches)
            final_status = (
                "completed_with_issues" if (errors or has_mismatch) else "completed"
            )
            persist_list_state(final_status)
            if has_mismatch:
                summary = (
                    f"⚠️ Selective download finished with media count mismatch ({list_file.name}) — "
                    f"{saved_posts} post(s), {total_saved_media} media downloaded "
                    f"(expected {total_expected_media}) across {batches_completed} batch(es) in {elapsed}s."
                )
            else:
                summary = (
                    f"✅ Selected posts downloaded ({list_file.name}) — "
                    f"{saved_posts} post(s), {total_saved_media} media downloaded "
                    f"across {batches_completed} batch(es) in {elapsed}s."
                )
            if warnings:
                summary += f" Warnings: {len(warnings)}."
            if errors:
                summary += f" Errors: {len(errors)}."
            flush_summary(
                final_status,
                total_queued=len(all_items),
                pending_count=0,
                total_batches=batches_completed,
            )
            log.info(summary)
            notify(summary)
            return 0 if not (errors or has_mismatch) else 1
    except KeyboardInterrupt:
        persist_list_state("interrupted")
        flush_summary("interrupted", note=interrupt_state["note"])
        log.info(interrupt_state["note"])
        return 130
    except (PlaywrightError, OSError, RuntimeError) as err:
        persist_list_state("error")
        flush_summary("error", note=f"{type(err).__name__}: {err}")
        log.exception("Unexpected error during selective download automation")
        notify(
            f"❌ Instagram selective download stopped with an error: {type(err).__name__}: {err}"
        )
        return 1
    finally:
        if not summary_state["finalized"]:
            try:
                flush_summary("interrupted", note=interrupt_state["note"])
            except OSError:
                pass
        if prev_usr2_handler is not None and hasattr(signal, "SIGUSR2"):
            signal.signal(signal.SIGUSR2, prev_usr2_handler)
        if prev_usr1_handler is not None and hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, prev_usr1_handler)
        if prev_term_handler is not None and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, prev_term_handler)
        if control_file is not None:
            try:
                control_file.unlink(missing_ok=True)
            except OSError:
                pass
        if not keep_chrome_open:
            close_launched_chrome(chrome_proc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Visually select specific Instagram posts/reels in Chrome into a JSON list "
            "and download them in batches of 5 via Media Downloader."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("select-and-download", "select", "download"),
        default="select-and-download",
        help="Workflow mode (default: select-and-download).",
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
        help="Target Instagram profile URL (used during selection phase).",
    )
    parser.add_argument(
        "--list-file",
        type=Path,
        default=None,
        help="Path to JSON (or .txt) list file under chrome_extension_media_downloader/lists/.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Number of posts/reels per batch before a long delay (default: {DEFAULT_BATCH_SIZE}).",
    )
    parser.add_argument(
        "--delay-min",
        type=int,
        default=DEFAULT_DELAY_MIN_MINUTES,
        help=f"Minimum whole-minute randomized delay between batches (default: {DEFAULT_DELAY_MIN_MINUTES}).",
    )
    parser.add_argument(
        "--delay-max",
        type=int,
        default=DEFAULT_DELAY_MAX_MINUTES,
        help=f"Maximum whole-minute randomized delay between batches (default: {DEFAULT_DELAY_MAX_MINUTES}).",
    )
    parser.add_argument(
        "--item-delay-min",
        type=int,
        default=DEFAULT_ITEM_DELAY_MIN_SECONDS,
        help=f"Minimum whole-second randomized delay between posts in a batch (default: {DEFAULT_ITEM_DELAY_MIN_SECONDS}).",
    )
    parser.add_argument(
        "--item-delay-max",
        type=int,
        default=DEFAULT_ITEM_DELAY_MAX_SECONDS,
        help=f"Maximum whole-second randomized delay between posts in a batch (default: {DEFAULT_ITEM_DELAY_MAX_SECONDS}).",
    )
    parser.add_argument(
        "--webhook-url",
        default=None,
        help="Discord webhook URL (overrides IG_DISCORD_WEBHOOK_URL in .env).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview downloads and delays without clicking download, sleeping, or posting to Discord.",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help=f"Chrome user-data-dir (overrides IG_CHROME_PROFILE_DIR; default: {DEFAULT_PROFILE_DIR}).",
    )
    parser.add_argument(
        "--chrome-bin",
        default="google-chrome",
        help="Chrome executable (default: google-chrome).",
    )
    parser.add_argument(
        "--cdp-host",
        default=CDP_HOST_DEFAULT,
        help=f"CDP host (default: {CDP_HOST_DEFAULT}).",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=None,
        help=f"CDP port (overrides IG_CDP_PORT in .env; default: {CDP_PORT_DEFAULT}).",
    )
    parser.add_argument(
        "--extension-dir",
        type=Path,
        default=None,
        help="Unpacked media-downloader extension directory to load via CDP.",
    )
    parser.add_argument(
        "--no-load-extension",
        action="store_true",
        help="Skip CDP Extensions.loadUnpacked.",
    )
    parser.add_argument(
        "--keep-chrome-open",
        action="store_true",
        help="Keep launched Chrome open when the script exits.",
    )
    parser.add_argument(
        "--stuck-timeout",
        type=float,
        default=300.0,
        help="Seconds to wait for a post's download toast before alerting and exiting (default: 300).",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=DEFAULT_LOG_FILE,
        help=f"Session log file (default: {DEFAULT_LOG_FILE}).",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=DEFAULT_SUMMARY_FILE,
        help=f"Summary file (default: {DEFAULT_SUMMARY_FILE}).",
    )
    parser.add_argument(
        "--control-file",
        type=Path,
        default=DEFAULT_CONTROL_FILE,
        help=f"Control file for TUI start-download/pause commands (default: {DEFAULT_CONTROL_FILE}).",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Reset all items in the JSON list back to pending and re-download.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_file, verbose=args.verbose)
    return run_automation(args)


if __name__ == "__main__":
    sys.exit(main())
