#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "playwright==1.64.1",
# ]
# ///
"""Automate downloading all Instagram profile posts row-by-row via Media Downloader.

Opens Chrome visibly (or attaches to an existing CDP Chrome instance), navigates to
the target Instagram profile URL (e.g. https://www.instagram.com/<user>/), downloads
every post/reel tile in the topmost unprocessed visual row (supporting 3-5+ columns
and partial final rows), waits a randomized whole-minute delay (default 5-10 min)
between rows, and repeats until the last row is complete.

Sends Discord webhook notifications on completion, warnings, download failures,
stuck downloads, login redirects, or page/network errors.

Usage:
    # Configure .env next to this script (copy .env.sample -> .env)
    uv run chrome_extension_media_downloader/ig_posts_auto.py --url https://www.instagram.com/<user>/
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
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

if __package__:
    from . import profile_scan
    from .extension_settings import (
        add_reload_argument,
        extension_directory,
        verify_media_downloader_extension,
    )
    from .extension_settings import (
        check_media_downloader_extension_entries as check_media_downloader_extension_entries,
    )
    from .ig_select_auto import click_post_page_download
else:
    import profile_scan
    from extension_settings import (
        add_reload_argument,
        extension_directory,
        verify_media_downloader_extension,
    )
    from extension_settings import (
        check_media_downloader_extension_entries as check_media_downloader_extension_entries,
    )
    from ig_select_auto import click_post_page_download


log = logging.getLogger("ig_posts_auto")
browser_log = logging.getLogger("ig_posts_auto.browser")

CDP_HOST_DEFAULT = "127.0.0.1"
CDP_PORT_DEFAULT = 9222
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = SCRIPT_DIR / ".env"
DEFAULT_LOG_FILE = SCRIPT_DIR / "ig_posts_auto.log"
DEFAULT_SUMMARY_FILE = SCRIPT_DIR / "ig_posts_auto_summary.txt"
DEFAULT_STATE_DIR = SCRIPT_DIR / ".state"
DEFAULT_PROFILE_DIR = Path.home() / ".mediadownloader-chrome-profile"
DEFAULT_EXT_DIR = SCRIPT_DIR.parent

DEFAULT_DELAY_MIN_MINUTES = 5
DEFAULT_DELAY_MAX_MINUTES = 10
DEFAULT_ITEM_DELAY_MIN_SECONDS = 5
DEFAULT_ITEM_DELAY_MAX_SECONDS = 30
ROW_TOP_TOLERANCE_PX = 24

LOGIN_RE = re.compile(r"/accounts/login", re.IGNORECASE)
POST_CODE_RE = re.compile(r"/(?:p|reel)/([^/?#]+)")
RESERVED_PATHS = {
    "accounts",
    "explore",
    "reels",
    "direct",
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

    # Browser console logs always go to the session log file; only show in terminal when --verbose.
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


GridTile = profile_scan.GridTile


def extract_saved_target(url: str) -> tuple[str, str] | None:
    """Return (username, collection_key) for an Instagram /<user>/saved/<collection>/ URL."""
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url.strip())
    host = parsed.netloc.lower()
    if "instagram.com" not in host or LOGIN_RE.search(parsed.path):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if (
        len(parts) >= 3
        and parts[0].lower() not in RESERVED_PATHS
        and parts[1].lower() == "saved"
    ):
        return parts[0], "/".join(parts[2:])
    return None


def normalize_profile_url(url: str) -> str:
    """Normalize an Instagram profile or saved-collection URL."""
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return f"{scheme}://{netloc}/"
    if (
        len(parts) >= 3
        and parts[0].lower() not in RESERVED_PATHS
        and parts[1].lower() == "saved"
    ):
        return f"{scheme}://{netloc}/{'/'.join(parts)}/"
    return f"{scheme}://{netloc}/{parts[0]}/"


def extract_profile_username(url: str) -> str | None:
    """Return the Instagram username for a valid profile URL, or None otherwise."""
    if not url:
        return None
    parsed = urllib.parse.urlsplit(url.strip())
    host = parsed.netloc.lower()
    if "instagram.com" not in host:
        return None
    if LOGIN_RE.search(parsed.path):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) == 1 and parts[0].lower() not in RESERVED_PATHS:
        return parts[0]
    return None


def extract_target_info(url: str) -> tuple[str, str | None] | None:
    """Return (username, saved_key_or_None) for a profile or saved-collection URL."""
    saved = extract_saved_target(url)
    if saved is not None:
        return saved
    username = extract_profile_username(url)
    if username is not None:
        return username, None
    return None


def extract_post_code(href: str) -> str | None:
    """Extract the post/reel shortcode from an Instagram tile href."""
    match = POST_CODE_RE.search(href or "")
    return match.group(1) if match else None


def group_tiles_into_rows(
    tiles: list[GridTile],
    top_tolerance_px: float = ROW_TOP_TOLERANCE_PX,
) -> list[list[GridTile]]:
    """Group grid tiles into visual rows by Y-coordinate, sorted top-to-bottom, left-to-right."""
    if not tiles:
        return []
    ordered = sorted(tiles, key=lambda t: (t.top, t.left))
    rows: list[list[GridTile]] = []
    row_anchor_top: float | None = None

    for tile in ordered:
        if row_anchor_top is None or abs(tile.top - row_anchor_top) > top_tolerance_px:
            rows.append([tile])
            row_anchor_top = tile.top
        else:
            rows[-1].append(tile)

    for row in rows:
        row.sort(key=lambda t: t.left)
    return rows


def choose_row_delay_minutes(min_minutes: int, max_minutes: int) -> int:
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


DOWNLOADING_COUNT_RE = re.compile(r"Downloading\s+(\d+)\s+files?", re.IGNORECASE)
SAVED_OF_RE = re.compile(r"Saved\s+(\d+)\s+of\s+(\d+)\s+files?", re.IGNORECASE)
ONLY_OF_RE = re.compile(r"Only\s+(\d+)\s+of\s+(\d+)\s+files?\s+saved", re.IGNORECASE)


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
        return int(m.group(1)), max(int(m.group(2)), progress_expected or 0)
    m = ONLY_OF_RE.search(t)
    if m:
        return int(m.group(1)), max(int(m.group(2)), progress_expected or 0)
    if t.startswith("Saved "):
        expected = progress_expected if progress_expected is not None else 1
        return 1, expected
    if kind == "error":
        return 0, progress_expected or 0
    return 0, progress_expected or 0


def checkpoint_path_for(
    state_dir: Path, username: str, saved_key: str | None = None
) -> Path:
    """Return the per-profile (or per-saved-folder) JSON checkpoint path."""
    return profile_scan.ig_checkpoint_path(state_dir, username, saved_key=saved_key)


def load_checkpoint(
    path: Path, *, legacy_paths: tuple[Path, ...] = ()
) -> dict[str, Any] | None:
    """Load an existing posts checkpoint JSON, or return None if absent/invalid."""
    return profile_scan.load_ig_checkpoint(path, legacy_paths=legacy_paths)


def save_checkpoint(path: Path, data: dict[str, Any]) -> None:
    """Atomically persist the posts checkpoint JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(tmp_path, path)


def clear_checkpoint(path: Path) -> None:
    """Remove a completed checkpoint file if it exists."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.debug("Could not delete checkpoint %s", path, exc_info=True)


def classify_resumed_tile(
    code: str,
    visible_codes_in_order: list[str],
    resumed_codes: set[str],
    prev_failed_codes: set[str],
    passed_resumed_block: bool,
) -> tuple[str, bool]:
    """Return (tag, updated_passed_resumed_block) for a tile during a resumed run.

    Tags:
      - 'RETRY': tile previously failed and is being retried on resume.
      - 'NEW': tile appeared above the previously-downloaded block on resume.
      - '': normal continuation past the pause point (or fresh run).
    """
    if code in prev_failed_codes:
        return "RETRY", passed_resumed_block
    if not resumed_codes or passed_resumed_block:
        return "", passed_resumed_block
    for visible_code in visible_codes_in_order:
        if visible_code == code:
            return "NEW", False
        if visible_code in resumed_codes:
            return "", True
    return "", passed_resumed_block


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


def write_posts_summary(
    summary_file: Path,
    *,
    status: str,
    username: str,
    profile_url: str,
    rows_completed: int,
    saved_posts: int,
    total_saved_media: int,
    total_expected_media: int,
    warnings_count: int,
    errors_count: int,
    mismatches_count: int,
    records: list[dict[str, Any]],
    note: str = "",
    resumed_history: list[dict[str, Any]] | None = None,
    new_posts_count: int = 0,
    elapsed_seconds: int | None = None,
    batch_unit: str = "row",
) -> None:
    """Atomically write the plain-text profile posts summary file."""
    summary_file.parent.mkdir(parents=True, exist_ok=True)
    match_label = "MATCH" if total_saved_media == total_expected_media else "MISMATCH"
    is_batch = batch_unit == "batch"
    unit_plural = "batches" if is_batch else "rows"
    completed_label = "Batches completed" if is_batch else "Rows completed"
    item_prefix = "Batch" if is_batch else "Row"
    slot_prefix = "Post" if is_batch else "Col"
    lines = [
        f"Status: {status}",
        f"Profile: @{username} ({profile_url})",
    ]
    if resumed_history:
        latest = resumed_history[-1]
        resume_note = (
            f"Resumed at: {latest.get('resumed_at', '?')} "
            f"(skipped {latest.get('skipped_count', 0)} previously downloaded"
        )
        if new_posts_count > 0:
            resume_note += f", {new_posts_count} new post(s) found"
        if len(resumed_history) > 1:
            resume_note += f", resume #{len(resumed_history)}"
        resume_note += ")"
        lines.append(resume_note)
    lines.extend(
        [
            f"{completed_label}: {rows_completed}",
            f"Total posts downloaded: {saved_posts}",
            f"Total media expected: {total_expected_media}",
            f"Total media downloaded: {total_saved_media} ({match_label})",
            f"Warnings: {warnings_count} | Errors: {errors_count} | Mismatches: {mismatches_count}",
        ]
    )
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
                f"- {item_prefix} {rec['row']}, {slot_prefix} {rec['col']}: {rec['url']} [{rec['status']}]{tag} "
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
                f"across {pluralize(rows_completed, batch_unit, unit_plural)}"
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
    tmp_path = summary_file.with_suffix(summary_file.suffix + ".tmp")
    tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp_path, summary_file)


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


def send_discord(
    webhook_url: str | None,
    message: str,
    dry_run: bool = False,
    *,
    user_agent: str = "ig-posts-auto/1.0",
) -> bool:
    """Post a message to a Discord webhook. Returns True on success."""
    if dry_run:
        log.info("[dry-run] Would notify Discord: %s", message)
        return True
    if not webhook_url or not webhook_url.strip():
        log.info("Discord webhook not configured; skipping notification.")
        return False
    content = message if len(message) <= 2000 else message[:1997] + "..."
    payload = json.dumps({"content": content}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url.strip(),
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": user_agent,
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
    log.info("Launching Chrome visibly with profile %s", profile_dir)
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
    """Restore Chrome's native download folder and filename handling after CDP attach.

    Playwright's connect_over_cdp overrides Browser.setDownloadBehavior to save
    downloads into a temporary directory with UUID filenames, bypassing the
    Media Downloader extension's filename format and Downloads folder.
    """
    cdp = browser.new_browser_cdp_session()
    cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
    return cdp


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


def read_visible_tiles(page: Any) -> list[GridTile]:
    """Read all profile grid post/reel tiles currently in the DOM (outside dialogs)."""
    raw_tiles = page.evaluate(
        """() => {
            const results = [];
            for (const a of document.querySelectorAll('a[href*="/p/"], a[href*="/reel/"]')) {
                if (a.closest('[role="dialog"]')) continue;
                const r = a.getBoundingClientRect();
                if (r.width < 100 || r.height < 100) continue;
                const href = a.getAttribute("href") || "";
                const btn = a.querySelector(':scope > .md-download-btn[data-md-kind="tile"]');
                results.push({
                    href,
                    top: r.top + window.scrollY,
                    left: r.left + window.scrollX,
                    width: r.width,
                    height: r.height,
                    has_btn: Boolean(btn),
                });
            }
            return results;
        }"""
    )
    tiles: list[GridTile] = []
    seen_in_pass: set[str] = set()
    for item in raw_tiles or []:
        code = extract_post_code(item["href"])
        if not code or code in seen_in_pass:
            continue
        seen_in_pass.add(code)
        tiles.append(
            GridTile(
                code=code,
                href=item["href"],
                top=float(item["top"]),
                left=float(item["left"]),
                width=float(item["width"]),
                height=float(item["height"]),
                has_btn=bool(item["has_btn"]),
            )
        )
    return tiles


def click_tile_download(page: Any, tile: GridTile, timeout_s: float = 15.0) -> bool:
    """Scroll tile into view, hover to reveal Media Downloader's button, and click it."""
    from playwright.sync_api import Error as PlaywrightError

    page.bring_to_front()
    selector = f'a[href="{tile.href}"]'
    link = page.locator(selector).first
    try:
        link.scroll_into_view_if_needed(timeout=5000)
    except PlaywrightError:
        log.debug("scroll_into_view_if_needed failed for %s", tile.href, exc_info=True)

    btn = link.locator(':scope > .md-download-btn[data-md-kind="tile"]')
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if btn.count() > 0:
                link.hover(timeout=5000)
                time.sleep(0.15)
                btn.first.click(timeout=5000)
                return True
        except PlaywrightError:
            log.debug("Waiting for tile button on %s", tile.href, exc_info=True)
        time.sleep(0.25)
    return False


MULTI_FILE_TOAST_EXTRA_SECONDS = 20.0
MULTI_FILE_TOAST_MAX_SECONDS = 300.0


def wait_for_download_toast(
    page: Any,
    before_seq: int,
    timeout_s: float,
    poll_s: float = 0.25,
) -> tuple[ToastState | None, int | None]:
    """Wait for a new terminal Media Downloader toast (date_set, warning, or error)."""
    started = time.monotonic()
    deadline = started + timeout_s
    progress_expected: int | None = None
    while time.monotonic() < deadline:
        state = read_toast(page)
        if state.seq > before_seq:
            if state.kind == "progress":
                parsed_expected = parse_progress_expected(state.text)
                if parsed_expected is not None:
                    progress_expected = parsed_expected
                    if parsed_expected > 1:
                        extra = (parsed_expected - 1) * min(
                            timeout_s, MULTI_FILE_TOAST_EXTRA_SECONDS
                        )
                        cap = max(timeout_s, MULTI_FILE_TOAST_MAX_SECONDS)
                        deadline = max(deadline, started + min(timeout_s + extra, cap))
            elif state.kind in ("date_set", "warning", "error"):
                return state, progress_expected
        time.sleep(poll_s)
    return None, progress_expected


def scroll_for_more_tiles(
    page: Any,
    known_codes: set[str],
    wait_s: float = 8.0,
) -> list[GridTile]:
    """Scroll to bottom and wait for Instagram to lazy-load tiles not in known_codes."""
    initial_height = page.evaluate("() => document.documentElement.scrollHeight")
    page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
    deadline = time.monotonic() + wait_s
    last_scroll_at = time.monotonic()

    while time.monotonic() < deadline:
        newly_loaded = [
            t for t in read_visible_tiles(page) if t.code not in known_codes
        ]
        if newly_loaded:
            return newly_loaded
        now_height = page.evaluate("() => document.documentElement.scrollHeight")
        if now_height > initial_height:
            initial_height = now_height
            page.evaluate(
                "() => window.scrollTo(0, document.documentElement.scrollHeight)"
            )
            last_scroll_at = time.monotonic()
            # Keep scrolling while the page is actively growing (e.g. skipping
            # many already-downloaded rows on resume).
            deadline = time.monotonic() + wait_s
        elif time.monotonic() - last_scroll_at > 2.5:
            # One extra nudge in case the scroll observer needs a small delta.
            page.evaluate(
                "() => { window.scrollBy(0, -120); window.scrollTo(0, document.documentElement.scrollHeight); }"
            )
            last_scroll_at = time.monotonic()
        time.sleep(0.5)

    return [t for t in read_visible_tiles(page) if t.code not in known_codes]


def sleep_interruptible(
    seconds: float, stop_check: Callable[[], bool] | None = None
) -> bool:
    """Sleep in 1-second slices so Ctrl+C or pause requests interrupt promptly.

    Returns True if stopped early by stop_check, False if the full duration elapsed.
    """
    end = time.monotonic() + seconds
    while True:
        if stop_check is not None and stop_check():
            return True
        remaining = end - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(1.0, remaining))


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
        pacing = profile_scan.resolve_pacing_values(
            "IG",
            os.environ,
            defaults={
                "batch_size": None,
                "item_delay_min": DEFAULT_ITEM_DELAY_MIN_SECONDS,
                "item_delay_max": DEFAULT_ITEM_DELAY_MAX_SECONDS,
                "delay_min": DEFAULT_DELAY_MIN_MINUTES,
                "delay_max": DEFAULT_DELAY_MAX_MINUTES,
            },
            overrides={
                "batch_size": getattr(args, "batch_size", None),
                "item_delay_min": getattr(args, "item_delay_min", None),
                "item_delay_max": getattr(args, "item_delay_max", None),
                "delay_min": getattr(args, "delay_min", None),
                "delay_max": getattr(args, "delay_max", None),
            },
        )
        batch_size = pacing["batch_size"]
        row_delay_min = int(pacing["delay_min"])  # type: ignore[arg-type]
        row_delay_max = int(pacing["delay_max"])  # type: ignore[arg-type]
        item_delay_min = int(pacing["item_delay_min"])  # type: ignore[arg-type]
        item_delay_max = int(pacing["item_delay_max"])  # type: ignore[arg-type]
        if batch_size is not None and batch_size < 1:
            raise ValueError(f"--batch-size must be >= 1 (got {batch_size}).")
        choose_row_delay_minutes(row_delay_min, row_delay_max)
        choose_item_delay_seconds(item_delay_min, item_delay_max)
        cdp_port = resolve_cdp_port(args.cdp_port)
    except ValueError as err:
        log.error("%s", err)
        return 2
    batch_unit = "batch" if batch_size is not None else "row"
    batch_label = "Batch" if batch_size is not None else "Row"
    slot_label = "Post" if batch_size is not None else "Col"

    env_url = os.environ.get("IG_URL", "").strip() or os.environ.get("URL", "").strip()
    raw_url = (args.url or env_url).strip()
    if not raw_url:
        msg = "No target profile URL provided. Pass --url https://www.instagram.com/<user>/ or set IG_URL in .env."
        log.error(msg)
        return 2

    target_info = extract_target_info(raw_url)
    if not target_info:
        msg = (
            f"Unsupported profile or saved URL {raw_url!r}; expected "
            "https://www.instagram.com/<username>/ or "
            "https://www.instagram.com/<username>/saved/<collection>/"
        )
        log.error(msg)
        notify(f"❌ {msg}")
        return 2
    username, saved_key = target_info
    profile_url = normalize_profile_url(raw_url)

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

    keep_chrome_open = False
    interrupt_state = {"note": "Interrupted by user (Ctrl+C)."}
    prev_term_handler = None
    if hasattr(signal, "SIGTERM"):

        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            interrupt_state["note"] = "Terminated by signal (SIGTERM)."
            raise KeyboardInterrupt

        prev_term_handler = signal.signal(signal.SIGTERM, _handle_sigterm)

    started_at = time.monotonic()
    cp_path = checkpoint_path_for(args.state_dir, username, saved_key=saved_key)
    legacy_cp_paths = profile_scan.ig_legacy_checkpoint_paths(
        args.state_dir, username, saved_key=saved_key
    )
    completed_codes: set[str] = set()
    resumed_codes: set[str] = set()
    prev_failed_codes: set[str] = set()
    failed_codes: set[str] = set()
    rows_completed = 0
    saved_posts = 0
    total_saved_media = 0
    total_expected_media = 0
    new_posts_count = 0
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    errors: list[str] = []
    mismatches: list[str] = []
    resumed_history: list[dict[str, Any]] = []
    passed_resumed_block = False
    previous_results: dict[str, dict[str, Any]] = {}

    pause_state = {"requested": False}
    prev_usr1_handler = None
    if hasattr(signal, "SIGUSR1"):

        def _handle_pause_signal(_signum: int, _frame: Any) -> None:
            if not pause_state["requested"]:
                pause_state["requested"] = True
                log.info(
                    "Pause requested — will stop cleanly after finishing the current row."
                )

        prev_usr1_handler = signal.signal(signal.SIGUSR1, _handle_pause_signal)

    def persist_checkpoint(status: str) -> None:
        if args.dry_run:
            return
        save_checkpoint(
            cp_path,
            {
                "version": 2,
                "kind": "saved" if saved_key else "posts",
                "username": username,
                "url": profile_url,
                "status": status,
                "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "completed_codes": sorted(completed_codes),
                "failed_codes": sorted(failed_codes),
                "rows_completed": rows_completed,
                "saved_posts": saved_posts,
                "total_saved_media": total_saved_media,
                "total_expected_media": total_expected_media,
                "new_posts_count": new_posts_count,
                "warnings": warnings,
                "errors": errors,
                "mismatches": mismatches,
                "records": records,
                "resumed_history": resumed_history,
            },
        )

    summary_state = {"finalized": False}

    def flush_summary(status: str, note: str = "") -> None:
        if status != "running":
            summary_state["finalized"] = True
        write_posts_summary(
            args.summary_file,
            status=status,
            username=username,
            profile_url=profile_url,
            rows_completed=rows_completed,
            saved_posts=saved_posts,
            total_saved_media=total_saved_media,
            total_expected_media=total_expected_media,
            warnings_count=len(warnings),
            errors_count=len(errors),
            mismatches_count=len(mismatches),
            records=records,
            note=note,
            resumed_history=resumed_history,
            new_posts_count=new_posts_count,
            elapsed_seconds=int(time.monotonic() - started_at),
            batch_unit=batch_unit,
        )

    resources = ExitStack()
    try:
        if not args.dry_run:
            resources.enter_context(profile_scan.profile_lock(cp_path))
        if args.fresh and not args.dry_run:
            clear_checkpoint(cp_path)
        checkpoint = (
            None
            if args.fresh
            else load_checkpoint(cp_path, legacy_paths=legacy_cp_paths)
        )
        if checkpoint is not None:
            completed_codes = {
                str(c) for c in checkpoint.get("completed_codes", []) if str(c)
            }
            resumed_codes = set(completed_codes)
            prev_failed_codes = {
                str(c)
                for c in checkpoint.get("failed_codes", [])
                if str(c) and str(c) not in completed_codes
            }
            failed_codes = set(prev_failed_codes)
            rows_completed = int(checkpoint.get("rows_completed", 0))
            saved_posts = len(completed_codes)
            total_saved_media = int(checkpoint.get("total_saved_media", 0))
            total_expected_media = int(checkpoint.get("total_expected_media", 0))
            new_posts_count = int(checkpoint.get("new_posts_count", 0))
            records = list(checkpoint.get("records", []))
            for record in records:
                code = extract_post_code(record.get("url", ""))
                if code:
                    previous_results[code] = record
            if previous_results:
                total_saved_media = sum(
                    record["saved"] for record in previous_results.values()
                )
                total_expected_media = sum(
                    record["expected"] for record in previous_results.values()
                )
            warnings = list(checkpoint.get("warnings", []))
            errors = list(checkpoint.get("errors", []))
            mismatches = list(checkpoint.get("mismatches", []))
            resumed_history = list(checkpoint.get("resumed_history", []))
            resumed_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
            resume_entry = {
                "resumed_at": resumed_at,
                "skipped_count": len(resumed_codes),
            }
            resumed_history.append(resume_entry)
            records.append({"kind": "resume_marker", **resume_entry})
            log.info(
                "Resuming @%s from checkpoint (%d completed post(s) will be skipped, %d failed post(s) will retry).",
                username,
                len(resumed_codes),
                len(prev_failed_codes),
            )

        starting_rows = rows_completed
        flush_summary("running")
        with sync_playwright() as pw, ExitStack() as stack:
            try:
                browser = pw.chromium.connect_over_cdp(cdp_url)
                context = (
                    browser.contexts[0] if browser.contexts else browser.new_context()
                )
                _download_cdp = restore_default_download_behavior(browser)
                ext_dir = (
                    None
                    if args.no_load_extension
                    else extension_directory(args.extension_dir, DEFAULT_EXT_DIR)
                )
                tabs = profile_scan.ProfileTabs(
                    context, stack, keep_open=lambda: keep_chrome_open
                )
                page = tabs.listing

                def _on_console(msg: Any) -> None:
                    try:
                        text = msg.text
                        browser_log.info("[console.%s] %s", msg.type, text)
                        if "[mediadownloader]" in text:
                            log.info("[browser] %s", text)
                    except PlaywrightError:
                        log.debug(
                            "Failed to capture browser console message", exc_info=True
                        )

                def _on_weberror(err: Any) -> None:
                    browser_log.error("[pageerror] %s", err.error)

                context.on("console", _on_console)
                context.on("weberror", _on_weberror)
            except (PlaywrightError, OSError, RuntimeError) as err:
                msg = f"Failed to connect to Chrome or initialize browser page: {err}"
                log.error(msg)
                notify(f"❌ Instagram profile automation failed before starting: {msg}")
                return 2

            ext_ok, ext_msg = verify_media_downloader_extension(
                context, ext_dir, reload_extension=args.reload_chrome_extension
            )
            if not ext_ok:
                flush_summary("error", note=ext_msg)
                log.error(ext_msg)
                notify(f"❌ {ext_msg}")
                return 2
            log.info(ext_msg)

            log.info("Opening %s", profile_url)
            try:
                response = page.goto(
                    profile_url, wait_until="domcontentloaded", timeout=30000
                )
            except (PlaywrightTimeoutError, PlaywrightError) as err:
                msg = f"Failed to load {profile_url}: {err}"
                log.error(msg)
                notify(f"❌ Instagram page failed to load: {msg}")
                return 1

            if response is not None and response.status >= 400:
                msg = f"HTTP {response.status} loading {profile_url}"
                log.error(msg)
                notify(f"❌ Instagram page failed to load: {msg}")
                return 1

            time.sleep(3.5)

            if LOGIN_RE.search(page.url):
                keep_chrome_open = True
                msg = f"Instagram redirected to login ({page.url}). Please log in manually in Chrome."
                log.error(msg)
                notify(f"⚠️ {msg}")
                return 2

            page_err = read_page_error(page)
            if page_err:
                msg = f"Instagram error on {page.url}: {page_err}"
                log.error(msg)
                notify(f"❌ {msg}")
                return 1

            install_toast_observer(page)

            full_scan = args.scan_mode == "full-first"
            initial_wait = profile_scan.IG_FULL_SCAN_IDLE_SECONDS if full_scan else 12.0
            initial_deadline = time.monotonic() + initial_wait
            tiles = read_visible_tiles(page)
            while not tiles and time.monotonic() < initial_deadline:
                time.sleep(0.5)
                tiles = read_visible_tiles(page)

            if not tiles:
                if error := read_page_error(page):
                    raise RuntimeError(error)
                if LOGIN_RE.search(page.url):
                    keep_chrome_open = True
                    raise RuntimeError("Instagram sign-in required.")
                if (
                    full_scan
                    and not page.get_by_text(
                        re.compile(
                            r"no (?:posts|reels|saved posts|items)(?: yet)?|save photos and videos",
                            re.IGNORECASE,
                        ),
                        exact=False,
                    ).first.is_visible()
                ):
                    raise RuntimeError(
                        "Instagram did not show grid tiles or an empty-grid message before the scan timed out."
                    )
                log.info("No grid tiles found.")

            inventory = profile_scan.LinkInventory(
                None if args.dry_run else cp_path.with_suffix(".txt"),
                legacy_paths=tuple(p.with_suffix(".txt") for p in legacy_cp_paths),
            )

            def scroll_grid(seen: set[str]) -> list[GridTile]:
                nonlocal keep_chrome_open
                new = (
                    scroll_for_more_tiles(
                        page, seen, wait_s=profile_scan.IG_FULL_SCAN_IDLE_SECONDS
                    )
                    if full_scan
                    else scroll_for_more_tiles(page, seen)
                )
                if LOGIN_RE.search(page.url):
                    keep_chrome_open = True
                    raise RuntimeError("Instagram sign-in required.")
                if error := read_page_error(page):
                    raise RuntimeError(error)
                return new

            def paused() -> bool:
                return pause_state["requested"]

            rows = profile_scan.grid_rows(
                tiles,
                scroll_grid,
                group_tiles_into_rows,
                inventory,
                resumed_codes,
                paused,
            )
            if full_scan:
                flush_summary("running", note="Collecting links before downloading.")
            sequenced = profile_scan.sequence(
                rows, args.scan_mode, lambda: page.goto("about:blank"), paused
            )
            for current_row, visible_codes_in_order in profile_scan.rebatch_rows(
                sequenced, batch_size, paused
            ):
                if rows_completed > starting_rows:
                    delay_min = choose_row_delay_minutes(row_delay_min, row_delay_max)
                    if args.dry_run:
                        log.info(
                            "[dry-run] Would sleep %d minute(s) after %s %d before %s %d.",
                            delay_min,
                            batch_unit,
                            rows_completed,
                            batch_unit,
                            rows_completed + 1,
                        )
                    elif delay_min > 0:
                        log.info(
                            "%s %d complete. Sleeping %d minute(s) before %s %d...",
                            batch_label,
                            rows_completed,
                            delay_min,
                            batch_unit,
                            rows_completed + 1,
                        )
                        paused_during_sleep = sleep_interruptible(
                            delay_min * 60,
                            stop_check=lambda: pause_state["requested"],
                        )
                        if paused_during_sleep:
                            pause_note = (
                                f"Paused after {batch_unit} {rows_completed} "
                                f"({len(completed_codes)} completed post(s) saved to checkpoint)."
                            )
                            persist_checkpoint("paused")
                            flush_summary("paused", note=pause_note)
                            msg = (
                                f"⏸️ Paused profile posts for @{username} ({profile_url}) after {batch_unit} {rows_completed} — "
                                f"{saved_posts} post(s), {total_saved_media} media downloaded so far. "
                                "Re-run with the same URL to resume."
                            )
                            log.info(msg)
                            notify(msg)
                            return 0

                row_num = rows_completed + 1
                log.info(
                    "%s %d: %d post(s) (%s)",
                    batch_label,
                    row_num,
                    len(current_row),
                    ", ".join(t.code for t in current_row),
                )

                for col_idx, tile in enumerate(current_row, start=1):
                    post_url = tile.url
                    tile_tag, passed_resumed_block = classify_resumed_tile(
                        tile.code,
                        visible_codes_in_order,
                        resumed_codes,
                        prev_failed_codes,
                        passed_resumed_block,
                    )
                    tag_prefix = f"[{tile_tag}] " if tile_tag else ""
                    log.info(
                        "%s %d, %s %d/%d: %s%s",
                        batch_label,
                        row_num,
                        slot_label,
                        col_idx,
                        len(current_row),
                        tag_prefix,
                        post_url,
                    )
                    if args.dry_run:
                        log.info("[dry-run] Would click download for %s", post_url)
                        if tile_tag == "NEW":
                            new_posts_count += 1
                        saved_posts += 1
                        total_saved_media += 1
                        total_expected_media += 1
                        records.append(
                            {
                                "row": row_num,
                                "col": col_idx,
                                "url": post_url,
                                "status": "dry-run",
                                "tag": tile_tag,
                                "saved": 1,
                                "expected": 1,
                                "mismatch": False,
                                "detail": "",
                            }
                        )
                        flush_summary("running")
                        if col_idx < len(current_row):
                            item_delay = choose_item_delay_seconds(
                                item_delay_min, item_delay_max
                            )
                            log.info(
                                "[dry-run] Would sleep %d second(s) before next post.",
                                item_delay,
                            )
                        continue

                    download_page = page
                    before_seq = read_toast(page).seq
                    clicked = not full_scan and click_tile_download(page, tile)
                    if not clicked:
                        if not full_scan:
                            if LOGIN_RE.search(page.url):
                                keep_chrome_open = True
                                raise RuntimeError("Instagram sign-in required.")
                            log.info(
                                "Grid button unavailable for %s. Opening its permalink.",
                                post_url,
                            )
                            download_page = tabs.detail()
                            download_page.bring_to_front()
                        response = download_page.goto(
                            post_url, wait_until="domcontentloaded", timeout=30000
                        )
                        if LOGIN_RE.search(download_page.url):
                            keep_chrome_open = True
                            raise RuntimeError("Instagram sign-in required.")
                        if (
                            response and response.status >= 400
                        ) or not profile_scan.matches_ig_permalink(
                            download_page.url, tile.code
                        ):
                            failed_codes.add(tile.code)
                            persist_checkpoint("running")
                            log.warning("Could not open %s", post_url)
                            continue
                        install_toast_observer(download_page)
                        before_seq = read_toast(download_page).seq
                        clicked = click_post_page_download(
                            download_page, expected_code=tile.code
                        )
                    if not clicked:
                        page_err = read_page_error(download_page)
                        extra = f" (page shows: {page_err})" if page_err else ""
                        msg = (
                            f"Download button not found on row {row_num}, col {col_idx} "
                            f"({post_url}){extra}. Check that Media Downloader is enabled."
                        )
                        failed_codes.add(tile.code)
                        persist_checkpoint("error")
                        flush_summary("error", note=msg)
                        log.error(msg)
                        notify(f"⚠️ {msg}")
                        return 1

                    toast, progress_expected = wait_for_download_toast(
                        download_page,
                        before_seq=before_seq,
                        timeout_s=args.stuck_timeout,
                    )
                    if toast is None:
                        page_err = read_page_error(download_page)
                        extra = f" (page shows: {page_err})" if page_err else ""
                        msg = (
                            f"Stuck waiting {int(args.stuck_timeout)}s for download completion "
                            f"on row {row_num}, col {col_idx} ({post_url}){extra}. Please check manually."
                        )
                        failed_codes.add(tile.code)
                        persist_checkpoint("error")
                        flush_summary("error", note=msg)
                        log.error(msg)
                        notify(f"⚠️ {msg}")
                        return 1

                    item_saved, item_expected = parse_toast_counts(
                        toast.text, toast.kind, progress_expected
                    )
                    previous = previous_results.get(tile.code)
                    if previous:
                        item_expected = max(item_expected, previous["expected"])
                        total_saved_media -= previous["saved"]
                        total_expected_media -= previous["expected"]
                    item_mismatch = item_saved != item_expected
                    total_saved_media += item_saved
                    total_expected_media += item_expected

                    if toast.kind == "error" or item_mismatch or item_saved <= 0:
                        log.error("Download error on %s: %s", post_url, toast.text)
                        errors.append(f"{post_url}: {toast.text}")
                        failed_codes.add(tile.code)
                        item_status = "error"
                        item_detail = toast.text
                        notify(f"❌ Download failed on {post_url}: {toast.text}")
                    elif toast.kind == "warning":
                        log.warning("Download warning on %s: %s", post_url, toast.text)
                        warnings.append(f"{post_url}: {toast.text}")
                        completed_codes.add(tile.code)
                        failed_codes.discard(tile.code)
                        if tile_tag == "NEW":
                            new_posts_count += 1
                        saved_posts += 1
                        item_status = "warning"
                        item_detail = toast.text
                        notify(f"⚠️ Downloaded with warning on {post_url}: {toast.text}")
                    else:
                        log.info("Saved %s (%s)", post_url, toast.text)
                        completed_codes.add(tile.code)
                        failed_codes.discard(tile.code)
                        if tile_tag == "NEW":
                            new_posts_count += 1
                        saved_posts += 1
                        item_status = "ok"
                        item_detail = ""

                    if item_mismatch:
                        mismatch_msg = (
                            f"⚠️ Media count mismatch on {post_url}: "
                            f"downloaded {item_saved} of {item_expected} expected ({toast.text})"
                        )
                        mismatches.append(mismatch_msg)
                        log.warning(mismatch_msg)
                        notify(mismatch_msg)

                    records.append(
                        {
                            "row": row_num,
                            "col": col_idx,
                            "url": post_url,
                            "status": item_status,
                            "tag": tile_tag,
                            "saved": item_saved,
                            "expected": item_expected,
                            "mismatch": item_mismatch,
                            "detail": item_detail,
                        }
                    )
                    persist_checkpoint("running")
                    flush_summary("running")

                    if col_idx < len(current_row):
                        item_delay = choose_item_delay_seconds(
                            item_delay_min, item_delay_max
                        )
                        if item_delay > 0:
                            log.info(
                                "Sleeping %d second(s) before next post...",
                                item_delay,
                            )
                            sleep_interruptible(item_delay)

                rows_completed += 1
                persist_checkpoint("running")
                flush_summary("running")

                if pause_state["requested"]:
                    pause_note = (
                        f"Paused after {batch_unit} {rows_completed} "
                        f"({len(completed_codes)} completed post(s) saved to checkpoint)."
                    )
                    persist_checkpoint("paused")
                    flush_summary("paused", note=pause_note)
                    msg = (
                        f"⏸️ Paused profile posts for @{username} ({profile_url}) after {batch_unit} {rows_completed} — "
                        f"{saved_posts} post(s), {total_saved_media} media downloaded so far. "
                        "Re-run with the same URL to resume."
                    )
                    log.info(msg)
                    notify(msg)
                    return 0

                if (
                    args.max_rows is not None
                    and rows_completed - starting_rows >= args.max_rows
                ):
                    log.info("Reached --max-rows=%d limit; stopping.", args.max_rows)
                    break

            limited = (
                args.max_rows is not None
                and rows_completed - starting_rows >= args.max_rows
            )
            status = (
                "paused"
                if paused() or limited
                else "completed_with_issues"
                if failed_codes
                else "completed"
            )
            persist_checkpoint(status)

            elapsed = int(time.monotonic() - started_at)
            unit_label = "batch(es)" if batch_unit == "batch" else "row(s)"
            if status == "paused":
                summary = f"Paused @{username} after {rows_completed} {unit_label}."
            elif failed_codes:
                summary = (
                    f"⚠️ Profile posts finished with unfinished downloads for @{username} ({profile_url}) — "
                    f"{saved_posts} post(s), {total_saved_media} media downloaded "
                    f"(expected {total_expected_media}) across {rows_completed} {unit_label} in {elapsed}s."
                )
            else:
                summary = (
                    f"✅ All profile posts downloaded for @{username} ({profile_url}) — "
                    f"{saved_posts} post(s), {total_saved_media} media downloaded "
                    f"across {rows_completed} {unit_label} in {elapsed}s."
                )
            if warnings:
                summary += f" Warnings: {len(warnings)}."
            if errors:
                summary += f" Errors: {len(errors)}."
            flush_summary(
                status,
                note=f"{len(failed_codes)} item(s) pending retry."
                if failed_codes
                else "",
            )
            log.info(summary)
            notify(summary)
            return int(bool(failed_codes))
    except KeyboardInterrupt:
        if completed_codes or failed_codes:
            persist_checkpoint("interrupted")
        flush_summary("interrupted", note=interrupt_state["note"])
        log.info(interrupt_state["note"])
        return 130
    except (PlaywrightError, OSError, RuntimeError) as err:
        if completed_codes or failed_codes:
            persist_checkpoint("error")
        flush_summary("error", note=f"{type(err).__name__}: {err}")
        log.exception("Unexpected error during profile post automation")
        notify(
            f"❌ Instagram profile automation stopped with an error: {type(err).__name__}: {err}"
        )
        return 1
    finally:
        resources.close()
        if not summary_state["finalized"]:
            try:
                flush_summary("interrupted", note=interrupt_state["note"])
            except OSError:
                pass
        if prev_usr1_handler is not None and hasattr(signal, "SIGUSR1"):
            signal.signal(signal.SIGUSR1, prev_usr1_handler)
        if prev_term_handler is not None and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, prev_term_handler)
        if not keep_chrome_open:
            close_launched_chrome(chrome_proc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Auto-download Instagram profile posts row-by-row via Media Downloader "
            "with randomized whole-minute delays between rows and Discord alerts."
        )
    )
    profile_scan.add_scan_mode(parser)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"Path to .env file (default: {DEFAULT_ENV_FILE}).",
    )
    parser.add_argument(
        "--url",
        default=None,
        help=(
            "Target Instagram profile URL, e.g. https://www.instagram.com/<user>/ "
            "(overrides IG_URL in .env)."
        ),
    )
    parser.add_argument(
        "--webhook-url",
        default=None,
        help="Discord webhook URL (overrides IG_DISCORD_WEBHOOK_URL in .env; leave empty to disable).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Optional number of posts per batch (overrides IG_BATCH_SIZE in .env; default: one visual grid row).",
    )
    parser.add_argument(
        "--delay-min",
        type=int,
        default=None,
        help=f"Minimum whole-minute randomized delay between rows (overrides IG_DELAY_MIN in .env; default: {DEFAULT_DELAY_MIN_MINUTES}).",
    )
    parser.add_argument(
        "--delay-max",
        type=int,
        default=None,
        help=f"Maximum whole-minute randomized delay between rows (overrides IG_DELAY_MAX in .env; default: {DEFAULT_DELAY_MAX_MINUTES}).",
    )
    parser.add_argument(
        "--item-delay-min",
        type=int,
        default=None,
        help=f"Minimum whole-second randomized delay between posts in a row (overrides IG_ITEM_DELAY_MIN in .env; default: {DEFAULT_ITEM_DELAY_MIN_SECONDS}).",
    )
    parser.add_argument(
        "--item-delay-max",
        type=int,
        default=None,
        help=f"Maximum whole-second randomized delay between posts in a row (overrides IG_ITEM_DELAY_MAX in .env; default: {DEFAULT_ITEM_DELAY_MAX_SECONDS}).",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help="Optional cap on the number of rows to process in this run.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Walk through all rows and log actions without clicking download, sleeping, or posting to Discord.",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=None,
        help=(
            f"Chrome user-data-dir (overrides IG_CHROME_PROFILE_DIR in .env; "
            f"default: {DEFAULT_PROFILE_DIR})."
        ),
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
        help="Unpacked media-downloader extension directory to load via CDP (overrides EXTENSION_DIR in .env).",
    )
    loading = parser.add_mutually_exclusive_group()
    add_reload_argument(loading)
    loading.add_argument(
        "--no-load-extension",
        action="store_true",
        help="Skip CDP Extensions.loadUnpacked (use the extension already installed in the profile).",
    )
    parser.add_argument(
        "--stuck-timeout",
        type=float,
        default=300.0,
        help="Seconds to wait for a post's download toast before alerting Discord and exiting (default: 300).",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=DEFAULT_LOG_FILE,
        help=f"Session log file, overwritten each run (default: {DEFAULT_LOG_FILE}).",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=DEFAULT_SUMMARY_FILE,
        help=f"Plain-text summary file, overwritten each run and updated after every download (default: {DEFAULT_SUMMARY_FILE}).",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help=f"Directory for pause/resume checkpoint files (default: {DEFAULT_STATE_DIR}).",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore and clear any saved pause/resume checkpoint for this profile.",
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
