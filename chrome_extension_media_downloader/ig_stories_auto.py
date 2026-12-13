# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.64.1"]
# ///
"""Automate downloading Instagram stories via the Media Downloader Chrome extension.

Flow:
1. Open (or attach to) a visible WSL/desktop Google Chrome using a dedicated profile
   that is already logged into Instagram with Media Downloader installed/loaded.
2. Open https://www.instagram.com/ and click the first unseen story (or the very
   first story with --include-seen).
3. For each story slide:
   - Pause playback immediately once the story URL opens/changes (re-checking briefly
     for Instagram's post-transition auto-play flip) so short stories (<= 2s) do not
     auto-advance while the header and extension settle.
   - Skip ads (slides with an 'Ad'/'Sponsored' label in the synced story header).
   - Wait for the pre-download settle window (2s total while paused), click the Media
     Downloader story button (.md-download-btn[data-md-kind="story"]), and wait for
     the extension toast confirming the file was saved and date set.
   - Resume playback via the Play button (fallback: Space).
   - Wait for the story to advance (fast URL polling + slide fingerprint) or return to
     instagram.com.
4. Notify Discord via webhook (DISCORD_WEBHOOK_URL env var or --webhook-url):
   - When returned to instagram.com: all available stories downloaded.
   - If the story has not advanced after --stuck-timeout seconds (default 300s), press
     Next/ArrowRight and wait 3s; if it is still on the same story (or if waiting for a
     download toast times out), alert to check manually and exit non-zero.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if __package__:
    from .extension_settings import (
        add_reload_argument,
        extension_directory,
        verify_media_downloader_extension,
    )
    from .extension_settings import (
        check_media_downloader_extension_entries as check_media_downloader_extension_entries,
    )
else:
    from extension_settings import (
        add_reload_argument,
        extension_directory,
        verify_media_downloader_extension,
    )
    from extension_settings import (
        check_media_downloader_extension_entries as check_media_downloader_extension_entries,
    )

CDP_HOST_DEFAULT = "127.0.0.1"
CDP_PORT_DEFAULT = 9222
DEFAULT_PROFILE_DIR = Path.home() / ".mediadownloader-chrome-profile"
DEFAULT_EXT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_ENV_FILE = Path(__file__).resolve().parent / ".env"
DEFAULT_LOG_FILE = Path(__file__).resolve().parent / "ig_stories_auto.log"
DEFAULT_SUMMARY_FILE = Path(__file__).resolve().parent / "ig_stories_auto_summary.txt"
DEFAULT_START_URL = "https://www.instagram.com/"
STORY_BTN_SELECTOR = '.md-download-btn[data-md-kind="story"]'
STORY_TRAY_SELECTOR = 'div[role="button"][aria-label^="Story by "]'
PROFILE_AVATAR_SELECTOR = 'header img[alt*="profile picture"]'
VIEW_STORY_SELECTOR = (
    'button:has-text("View story"), div[role="button"]:has-text("View story")'
)
TOAST_Z_INDEX = "2147483000"
PRE_DOWNLOAD_SETTLE_SECONDS = 2.0
STUCK_RECOVERY_WAIT_SECONDS = 3.0
TRANSITION_PAUSE_RECHECK_SECONDS = 0.25
CONTROLS_READY_WAIT_SECONDS = 1.5

LOGIN_RE = re.compile(r"/(accounts/login|challenge|login)\b", re.IGNORECASE)
PAGE_ERROR_PATTERNS = (
    "sorry, this page isn't available",
    "something went wrong",
    "there's an issue and the page could not be loaded",
    "please wait a few minutes before you try again",
    "this page isn't working",
    "no internet",
)
RESERVED_PATHS = frozenset(
    {
        "accounts",
        "challenge",
        "direct",
        "explore",
        "p",
        "reel",
        "reels",
        "stories",
        "tv",
    }
)

log = logging.getLogger("ig_stories_auto")
browser_log = logging.getLogger("ig_stories_auto.browser")


def configure_logging(log_file: Path, verbose: bool = False) -> None:
    """Configure console + always-overwritten session file logging."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log_file.parent.mkdir(parents=True, exist_ok=True)

    file_handler = logging.FileHandler(log_file, mode="w", encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream_handler.setFormatter(fmt)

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


def normalize_url(url: str) -> str:
    """Normalize an Instagram URL for equality checks (scheme/host/path without trailing slash)."""
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.rstrip("/") or "/"
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"


def classify_url(url: str) -> str:
    """Return 'story', 'home', 'profile', 'login', or 'other' for an Instagram URL."""
    if not url:
        return "other"
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc.lower()
    if "instagram.com" not in host:
        return "other"
    if LOGIN_RE.search(parsed.path):
        return "login"
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return "home"
    if parts[0] == "stories":
        return "story"
    if len(parts) == 1 and parts[0].lower() not in RESERVED_PATHS:
        return "profile"
    return "other"


def classify_toast(text: str, bg: str = "") -> ToastState:
    """Classify a Media Downloader toast message."""
    t = text.strip()
    if not t:
        return ToastState("unknown", "", bg)
    if t.startswith("Downloading") or "The dates are set when they are done" in t:
        return ToastState("progress", t, bg)
    if t.startswith("Saved "):
        if "Date set." in t or "Dates set." in t:
            return ToastState("date_set", t, bg)
        if "not set:" in t or "Date not set" in t:
            return ToastState("warning", t, bg)
        return ToastState("date_set", t, bg)
    if t.startswith("Only ") or "failed" in t.lower() or "error" in t.lower():
        return ToastState("error", t, bg)
    m = re.match(r"rgba?\((\d+),\s*(\d+),\s*(\d+)", bg)
    if m:
        r, g, b = (int(x) for x in m.groups())
        if r > 150 and g < 90 and b < 90:
            return ToastState("error", t, bg)
        if r > 150 and 80 <= g <= 140 and b < 60:
            return ToastState("warning", t, bg)
    return ToastState("unknown", t, bg)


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


def extract_story_username(url: str) -> str:
    """Return the username from an Instagram /stories/<user>/... URL."""
    parts = [p for p in urllib.parse.urlsplit(url).path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "stories":
        return parts[1]
    return "unknown"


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


def write_story_summary(
    summary_file: Path,
    *,
    status: str,
    target_url: str,
    stories_by_user: dict[str, list[dict[str, Any]]],
    total_stories: int,
    total_saved_media: int,
    total_expected_media: int,
    warnings_count: int,
    errors_count: int,
    mismatches_count: int,
    note: str = "",
    skipped_ads: int = 0,
    elapsed_seconds: int | None = None,
) -> None:
    """Atomically write the plain-text story summary file."""
    summary_file.parent.mkdir(parents=True, exist_ok=True)
    match_label = (
        "MATCH"
        if total_saved_media == total_expected_media and mismatches_count == 0
        else "MISMATCH"
    )
    lines = [
        f"Status: {status}",
        f"Target: {target_url}",
        f"Users: {len(stories_by_user)}",
        f"Total stories downloaded: {total_stories}",
        f"Total media expected: {total_expected_media}",
        f"Total media downloaded: {total_saved_media} ({match_label})",
        f"Warnings: {warnings_count} | Errors: {errors_count} | Mismatches: {mismatches_count}",
    ]
    if note:
        lines.append(f"Note: {note}")
    lines.append("")
    lines.append("Stories per user:")
    if not stories_by_user:
        lines.append("  (none yet)")
    else:
        for user, entries in stories_by_user.items():
            lines.append(f"- {user} ({len(entries)}):")
            for entry in entries:
                flag = " [MISMATCH]" if entry["mismatch"] else ""
                detail = f" — {entry['detail']}" if entry["detail"] else ""
                lines.append(
                    f"  - {entry['url']} [{entry['status']}] "
                    f"media: {entry['saved']}/{entry['expected']}{flag}{detail}"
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
                f"  Downloaded: {pluralize(total_stories, 'story', 'stories')} "
                f"across {pluralize(len(stories_by_user), 'user')}, "
                f"{pluralize(total_saved_media, 'media file')} "
                f"(expected {total_expected_media} — {match_label})"
            ),
        ]
    )
    if skipped_ads > 0:
        lines.append(f"  Skipped ads: {skipped_ads}")
    if stories_by_user:
        lines.append("  Per user:")
        for user, entries in stories_by_user.items():
            user_label = user if user == "unknown" else f"@{user}"
            user_downloaded = sum(1 for e in entries if e.get("status") != "error")
            user_media = sum(int(e.get("saved", 0)) for e in entries)
            user_failed = sum(1 for e in entries if e.get("status") == "error")
            failed_note = f", {user_failed} failed" if user_failed > 0 else ""
            lines.append(
                f"    - {user_label}: {pluralize(user_downloaded, 'story', 'stories')}, "
                f"{pluralize(user_media, 'media file')}{failed_note}"
            )
    lines.append(
        f"  Issues: {pluralize(warnings_count, 'warning')}, "
        f"{pluralize(errors_count, 'error')}, "
        f"{pluralize(mismatches_count, 'mismatch', 'mismatches')}"
    )
    if note:
        lines.append(f"  Note: {note}")
    tmp_path = summary_file.with_suffix(summary_file.suffix + ".tmp")
    tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp_path, summary_file)


def detect_page_error(body_text: str) -> str | None:
    """Return the matched Instagram/browser error banner text, if present."""
    lower = body_text.lower()
    for pattern in PAGE_ERROR_PATTERNS:
        if pattern in lower:
            return pattern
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


def pick_story_index(aria_labels: list[str], include_seen: bool) -> int | None:
    """Pick the index of the first unseen story, or index 0 when include_seen is True."""
    if not aria_labels:
        return None
    if include_seen:
        return 0
    for idx, label in enumerate(aria_labels):
        if "not seen" in label.lower():
            return idx
    return None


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
            "User-Agent": "ig-stories-auto/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = 200 <= resp.status < 300
            if not ok:
                log.warning("Discord webhook returned HTTP %s", resp.status)
            return ok
    except (OSError, urllib.error.URLError) as err:
        log.error("Failed to send Discord notification: %s", err)
        return False


def cdp_up(cdp_url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{cdp_url}/json/version", timeout=1.5) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError):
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
    chrome_bin: str,
    profile_dir: Path,
    cdp_host: str,
    cdp_port: int,
) -> tuple[str, subprocess.Popen[bytes] | None]:
    """Ensure a visible Chrome instance is listening on CDP.

    Returns (cdp_url, chrome_proc) where chrome_proc is set only when this
    script launched Chrome (None when attaching to an already-running Chrome).
    """
    cdp_url = f"http://{cdp_host}:{cdp_port}"
    if cdp_up(cdp_url):
        log.info("Chrome already listening on %s; attaching", cdp_url)
        return cdp_url, None
    cmd = [
        chrome_bin,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={cdp_port}",
        f"--remote-debugging-address={cdp_host}",
        "--enable-unsafe-extension-debugging",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    log.info("Launching visible Chrome: %s", " ".join(cmd))
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(60):
        if cdp_up(cdp_url):
            log.info("Chrome CDP is ready")
            return cdp_url, proc
        time.sleep(0.5)
    close_launched_chrome(proc)
    raise RuntimeError(
        f"Chrome did not open {cdp_url} within 30s. If Chrome is already running with "
        f"profile {profile_dir} without --remote-debugging-port, close it and retry."
    )


def restore_default_download_behavior(browser: Any) -> Any:
    """Restore Chrome's native download folder and filename handling after CDP attach.

    Playwright's connect_over_cdp overrides Browser.setDownloadBehavior to save
    downloads into a temporary directory with UUID filenames, bypassing the
    Media Downloader extension's filename format and Downloads folder.
    """
    cdp = browser.new_browser_cdp_session()
    cdp.send("Browser.setDownloadBehavior", {"behavior": "default"})
    return cdp


def read_toast(page: Any) -> ToastState | None:
    """Read the currently visible Media Downloader toast, if any."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        raw = page.evaluate(
            """(zIndex) => {
                const divs = document.querySelectorAll('div');
                for (const el of divs) {
                    if (el.style && el.style.zIndex === zIndex) {
                        const cs = getComputedStyle(el);
                        if (cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0') {
                            return { text: (el.innerText || '').trim(), bg: cs.backgroundColor };
                        }
                    }
                }
                return null;
            }""",
            TOAST_Z_INDEX,
        )
    except PlaywrightError:
        log.debug("Failed to read toast during navigation", exc_info=True)
        return None
    if not raw or not raw.get("text"):
        return None
    return classify_toast(raw["text"], raw.get("bg", ""))


def blur_active_element(page: Any) -> None:
    """Remove focus from any button so pressing Space controls the story player."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        page.evaluate(
            """() => {
                if (document.activeElement && typeof document.activeElement.blur === 'function') {
                    document.activeElement.blur();
                }
            }"""
        )
    except PlaywrightError:
        log.debug("Failed to blur active element", exc_info=True)


def press_space(page: Any) -> None:
    blur_active_element(page)
    page.keyboard.press("Space")


def read_story_playback_state(page: Any) -> str:
    """Return 'playing', 'paused', or 'unknown' based on the active story card's control icon.

    A visible 'Play' icon means the story is currently paused; a visible 'Pause' icon
    means the story is currently playing. Prefers controls inside the active story card
    bounds before falling back to any visible control on the page.
    """
    from playwright.sync_api import Error as PlaywrightError

    try:
        state = page.evaluate(
            """() => {
                const card = ("""
            + STORY_CARD_BOUNDS_JS
            + """)();
                const isVisible = (el) => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const inCard = (el) => {
                    const r = el.getBoundingClientRect();
                    if (!(r.width > 0 && r.height > 0)) return false;
                    const cx = r.left + r.width / 2;
                    return cx >= card.left && cx <= card.right;
                };
                const plays = [...document.querySelectorAll('svg[aria-label="Play"]')];
                const pauses = [...document.querySelectorAll('svg[aria-label="Pause"]')];
                let hasPlay = plays.some(inCard);
                let hasPause = pauses.some(inCard);
                if (!hasPlay && !hasPause) {
                    hasPlay = plays.some(isVisible);
                    hasPause = pauses.some(isVisible);
                }
                if (hasPlay && !hasPause) return "paused";
                if (hasPause && !hasPlay) return "playing";
                if (hasPlay) return "paused";
                if (hasPause) return "playing";
                return "unknown";
            }"""
        )
        return state if isinstance(state, str) else "unknown"
    except PlaywrightError:
        log.debug("Failed to read story playback state", exc_info=True)
        return "unknown"


def _click_visible_svg_control(page: Any, aria_label: str) -> bool:
    """Click the first visible SVG control with the given aria-label."""
    from playwright.sync_api import Error as PlaywrightError

    loc = page.locator(f'svg[aria-label="{aria_label}"]')
    try:
        count = loc.count()
        for idx in range(count):
            item = loc.nth(idx)
            if item.is_visible():
                item.click(timeout=3000)
                return True
    except PlaywrightError:
        log.debug("Click on %s icon failed", aria_label, exc_info=True)
    return False


def _click_visible_svg_control_js(page: Any, aria_label: str) -> bool:
    """Fallback DOM click on the visible SVG control's clickable button ancestor."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        return bool(
            page.evaluate(
                """(label) => {
                    const card = ("""
                + STORY_CARD_BOUNDS_JS
                + """)();
                    const els = [...document.querySelectorAll(`svg[aria-label="${label}"]`)];
                    const visible = els.filter((el) => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0;
                    });
                    const preferred = visible.find((el) => {
                        const r = el.getBoundingClientRect();
                        const cx = r.left + r.width / 2;
                        return cx >= card.left && cx <= card.right;
                    }) || visible[0];
                    if (!preferred) return false;
                    const target = preferred.closest('[role="button"], button') || preferred;
                    target.click();
                    return true;
                }""",
                aria_label,
            )
        )
    except PlaywrightError:
        log.debug("JS click on %s icon failed", aria_label, exc_info=True)
        return False


def _wait_for_playback_state(
    page: Any, expected: str, timeout_s: float = 0.8, poll_s: float = 0.05
) -> bool:
    """Poll briefly until the story playback state matches expected."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if read_story_playback_state(page) == expected:
            return True
        time.sleep(poll_s)
    return read_story_playback_state(page) == expected


def pause_story(page: Any) -> bool:
    """Pause the current story idempotently via Pause button (fallback: Space).

    Verifies the Play button is not already shown (paused) before every click or
    Space fallback so a paused story is never accidentally toggled back to playing.
    """
    state = read_story_playback_state(page)
    if state == "paused":
        return True
    if state != "playing":
        return False
    if _click_visible_svg_control(page, "Pause") and _wait_for_playback_state(
        page, "paused"
    ):
        return True
    if read_story_playback_state(page) == "paused":
        return True
    if _click_visible_svg_control_js(page, "Pause") and _wait_for_playback_state(
        page, "paused"
    ):
        return True
    if read_story_playback_state(page) != "playing":
        return read_story_playback_state(page) == "paused"
    press_space(page)
    if _wait_for_playback_state(page, "paused"):
        return True
    return read_story_playback_state(page) == "paused"


def settle_while_paused(
    page: Any,
    current_url: str,
    duration_s: float,
    poll_s: float = 0.2,
) -> bool:
    """Wait duration_s before downloading, keeping the story paused if it auto-plays.

    Returns True if still on current_url, or False if the story URL changed / exited.
    """
    current_norm = normalize_url(current_url)
    deadline = time.monotonic() + max(0.0, duration_s)
    while True:
        if getattr(page, "is_closed", lambda: False)():
            raise RuntimeError("Chrome story tab was closed.")
        now_url = page.url
        if classify_url(now_url) != "story" or normalize_url(now_url) != current_norm:
            return False
        state = read_story_playback_state(page)
        if state == "playing":
            log.debug("Story resumed during settle wait; pausing again")
            pause_story(page)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_s, remaining))
    # Final check right before downloading: only click Pause if currently playing.
    if read_story_playback_state(page) == "playing":
        pause_story(page)
    return classify_url(page.url) == "story" and normalize_url(page.url) == current_norm


def pause_story_on_entry(
    page: Any,
    *,
    controls_wait_s: float = CONTROLS_READY_WAIT_SECONDS,
    recheck_s: float = TRANSITION_PAUSE_RECHECK_SECONDS,
    poll_s: float = 0.05,
) -> bool:
    """Pause immediately when entering a story slide, guarding against transition flips.

    If playback controls have not mounted yet (e.g. opening the first story from the
    tray), waits briefly until either Play or Pause appears. If the slide initially
    reports 'paused' (which Instagram briefly displays right after a paused ArrowRight
    transition before auto-playing ~120ms later), re-checks after recheck_s and pauses
    again if playback started.
    """
    initial_state = read_story_playback_state(page)
    if initial_state == "unknown":
        deadline = time.monotonic() + controls_wait_s
        while initial_state == "unknown" and time.monotonic() < deadline:
            if classify_url(getattr(page, "url", "")) != "story":
                return False
            time.sleep(poll_s)
            initial_state = read_story_playback_state(page)

    if initial_state == "paused":
        if recheck_s > 0:
            time.sleep(recheck_s)
        if classify_url(getattr(page, "url", "")) != "story":
            return False
        if read_story_playback_state(page) != "paused":
            return pause_story(page)
        return True

    return pause_story(page)


def resume_story(page: Any) -> bool:
    """Resume the current story idempotently via Play button (fallback: Space).

    Verifies the Pause button is not already shown (playing) before every click or
    Space fallback so a playing story is never accidentally toggled back to paused.
    """
    state = read_story_playback_state(page)
    if state == "playing":
        return True
    if state != "paused":
        return False
    if _click_visible_svg_control(page, "Play") and _wait_for_playback_state(
        page, "playing"
    ):
        return True
    if read_story_playback_state(page) == "playing":
        return True
    if _click_visible_svg_control_js(page, "Play") and _wait_for_playback_state(
        page, "playing"
    ):
        return True
    if read_story_playback_state(page) != "paused":
        return read_story_playback_state(page) == "playing"
    press_space(page)
    if _wait_for_playback_state(page, "playing"):
        return True
    return read_story_playback_state(page) == "playing"


@dataclass(frozen=True)
class StoryHeaderState:
    username: str
    has_ad_label: bool
    has_time: bool


def is_story_ad_label(text: str) -> bool:
    """Return True if a story header label indicates an advertisement."""
    return text.strip().lower() in ("ad", "sponsored")


def is_header_synced_with_url(header: StoryHeaderState, expected_username: str) -> bool:
    """Return True when the rendered story header username matches the URL username."""
    expected = expected_username.strip().lower()
    actual = header.username.strip().lower()
    if not expected or expected == "unknown":
        return True
    if not actual:
        return False
    return actual == expected


def is_header_ad(header: StoryHeaderState, expected_username: str = "") -> bool:
    """Return True only when the synced story header shows an Ad label and no timestamp."""
    if header.has_time or not header.has_ad_label:
        return False
    expected = expected_username.strip().lower()
    actual = header.username.strip().lower()
    if expected and expected != "unknown" and actual and actual != expected:
        return False
    return True


# The active card can sit off center when Instagram shifts the story tray.
# Playback and navigation controls belong to the active card, unlike preview media.
STORY_CARD_BOUNDS_JS = """() => {
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const visible = (r) => r.width > 0 && r.height > 0 &&
        r.right > 0 && r.left < vw && r.bottom > 0 && r.top < vh;
    const controls = document.querySelectorAll(
        'svg[aria-label="Play"], svg[aria-label="Pause"], ' +
        'svg[aria-label="Next"], svg[aria-label="Previous"]'
    );
    const isCard = (r) => visible(r) && r.top < vh * 0.2 &&
        r.width >= 120 && r.height > vh * 0.45 && r.width <= r.height;
    for (const control of controls) {
        if (!visible(control.getBoundingClientRect())) continue;
        for (let parent = control.parentElement; parent; parent = parent.parentElement) {
            const bounds = parent.getBoundingClientRect();
            if (isCard(bounds)) return bounds;
        }
    }
    // The viewer can briefly render media before it adds its controls.
    const media = [...document.querySelectorAll('video, img')].map(el => el.getBoundingClientRect())
        .filter(r => visible(r) && r.width >= 120 && r.height > vh * 0.45)
        .sort((a, b) => b.width * b.height - a.width * a.height);
    if (media.length) return {left: media[0].left, right: media[0].right, top: 0};
    return {left: vw / 2 - 300, right: vw / 2 + 300, top: 0};
}"""


def read_story_header_state(page: Any) -> StoryHeaderState:
    """Read the profile link, ad label, and timestamp from the active card header."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        raw = page.evaluate(
            """(reserved) => {
                const card = ("""
            + STORY_CARD_BOUNDS_JS
            + """)();
                const reservedSet = new Set(reserved);
                const inHeader = (r) =>
                    r.width > 0 &&
                    r.height > 0 &&
                    r.y >= Math.max(0, card.top) &&
                    r.y < card.top + 150 &&
                    r.right > card.left && r.left < card.right;

                let username = "";
                const links = [];
                for (const a of document.querySelectorAll("a[href]")) {
                    const r = a.getBoundingClientRect();
                    if (!inHeader(r)) continue;
                    const href = a.getAttribute("href") || "";
                    if (!href.startsWith("/")) continue;
                    const path = href.split("?")[0].split("#")[0];
                    const parts = path.split("/").filter(Boolean);
                    if (parts.length !== 1) continue;
                    const candidate = parts[0];
                    if (reservedSet.has(candidate.toLowerCase())) continue;
                    links.push({ user: candidate, x: r.x, y: r.y });
                }
                if (links.length) {
                    links.sort((a, b) => a.y - b.y || a.x - b.x);
                    username = links[0].user;
                }

                const labels = [];
                for (const el of document.querySelectorAll("span, div, [aria-label]")) {
                    const accessibleLabel = el.getAttribute("aria-label")?.trim().toLowerCase();
                    const hasText = el.children.length === 0 && !el.closest("a");
                    const text = hasText ? el.textContent.trim().toLowerCase() : "";
                    const label = [accessibleLabel, text].find(value => value === "ad" || value === "sponsored");
                    if (label && inHeader(el.getBoundingClientRect())) labels.push(label);
                }

                const hasTime = [...document.querySelectorAll("time")].some((t) => {
                    const dt = t.getAttribute("datetime") || "";
                    return Boolean(dt) && inHeader(t.getBoundingClientRect());
                });

                return { username, labels, hasTime };
            }""",
            sorted(RESERVED_PATHS),
        )
        if not isinstance(raw, dict):
            return StoryHeaderState("", False, False)
        labels = raw.get("labels") or []
        return StoryHeaderState(
            username=str(raw.get("username") or ""),
            has_ad_label=any(is_story_ad_label(str(t)) for t in labels),
            has_time=bool(raw.get("hasTime")),
        )
    except PlaywrightError:
        log.debug("Failed to read story header state", exc_info=True)
        return StoryHeaderState("", False, False)


def wait_for_story_header_sync(
    page: Any,
    expected_username: str,
    timeout_s: float = 3.0,
    poll_s: float = 0.1,
) -> StoryHeaderState:
    """Wait until the center story header DOM catches up with page.url after a slide switch.

    Prevents reading a stale 'Ad' label from the previous advertiser right after
    Instagram updates page.url to the next real user's story.
    """
    deadline = time.monotonic() + timeout_s
    synced_without_meta_since: float | None = None
    expected_lower = expected_username.strip().lower()
    header = read_story_header_state(page)
    while time.monotonic() < deadline:
        if classify_url(page.url) != "story":
            return header
        if (
            expected_lower
            and expected_lower != "unknown"
            and extract_story_username(page.url).lower() != expected_lower
        ):
            return header
        if is_header_synced_with_url(header, expected_username):
            if header.has_time or header.has_ad_label:
                return header
            if synced_without_meta_since is None:
                synced_without_meta_since = time.monotonic()
            elif time.monotonic() - synced_without_meta_since >= 0.4:
                return header
        time.sleep(poll_s)
        header = read_story_header_state(page)
    return header


def is_story_ad(page: Any, expected_username: str = "") -> bool:
    """Return True when the active story card displays an 'Ad'/'Sponsored' label."""
    target_user = expected_username
    if not target_user and classify_url(getattr(page, "url", "")) == "story":
        target_user = extract_story_username(page.url)
    header = wait_for_story_header_sync(page, target_user)
    if classify_url(getattr(page, "url", "")) != "story":
        return False
    now_user = extract_story_username(page.url)
    if (
        target_user
        and target_user != "unknown"
        and now_user.lower() != target_user.lower()
    ):
        return False
    return is_header_ad(header, target_user)


def advance_to_next_story(page: Any) -> None:
    """Advance immediately to the next story slide via Next button (fallback: ArrowRight)."""
    if _click_visible_svg_control(page, "Next"):
        return
    if _click_visible_svg_control_js(page, "Next"):
        return
    blur_active_element(page)
    page.keyboard.press("ArrowRight")


def skip_story_ad(page: Any, current_url: str, return_url: str | None) -> str:
    """Advance past one ad, with one keyboard retry if its navigation control stalls."""
    fingerprint = read_story_fingerprint(page)
    advance_to_next_story(page)
    outcome, _ = wait_for_story_advance(
        page, current_url, fingerprint, return_url, timeout_s=10.0
    )
    if outcome == "timeout":
        blur_active_element(page)
        page.keyboard.press("ArrowRight")
        outcome, _ = wait_for_story_advance(
            page, current_url, fingerprint, return_url, timeout_s=10.0
        )
    return outcome


def read_story_fingerprint(page: Any) -> tuple[str, str]:
    """Return (time_datetime, active_media_src) for the active story slide.

    Filters out hidden 0x0 background feed elements and side preview cards so
    slide transitions are detected even when Instagram keeps the URL at
    /stories/<user>/ without a story ID across consecutive slides.
    """
    from playwright.sync_api import Error as PlaywrightError

    try:
        raw = page.evaluate(
            """() => {
                const card = ("""
            + STORY_CARD_BOUNDS_JS
            + """)();
                const center = (card.left + card.right) / 2;
                const inCard = (r) => r.x + r.width / 2 >= card.left && r.x + r.width / 2 <= card.right;
                const candidates = [];
                for (const v of document.querySelectorAll("video")) {
                    const r = v.getBoundingClientRect();
                    const src = v.currentSrc || v.src || "";
                    if (r.width > 200 && r.height > 200 && src && inCard(r)) {
                        candidates.push({
                            src,
                            area: r.width * r.height,
                            cx: r.x + r.width / 2,
                        });
                    }
                }
                for (const img of document.querySelectorAll("img")) {
                    const r = img.getBoundingClientRect();
                    const src = img.currentSrc || img.src || "";
                    if (r.width > 250 && r.height > 250 && src && inCard(r)) {
                        candidates.push({
                            src,
                            area: r.width * r.height,
                            cx: r.x + r.width / 2,
                        });
                    }
                }
                candidates.sort(
                    (a, b) =>
                        (b.area - a.area) ||
                        (Math.abs(a.cx - center) - Math.abs(b.cx - center))
                );
                const media = candidates.length ? candidates[0].src : "";

                const times = [...document.querySelectorAll("time")]
                    .map((t) => {
                        const r = t.getBoundingClientRect();
                        return {
                            dt: t.getAttribute("datetime") || "",
                            x: r.x,
                            y: r.y,
                            w: r.width,
                            h: r.height,
                        };
                    })
                    .filter((t) => t.w > 0 && t.h > 0 && t.y >= Math.max(0, card.top) && t.y < card.top + 150 && t.dt && inCard({x:t.x, width:t.w}));
                times.sort(
                    (a, b) =>
                        Math.abs(a.x + a.w / 2 - center) -
                        Math.abs(b.x + b.w / 2 - center)
                );
                const dt = times.length ? times[0].dt : "";
                return { dt, media };
            }"""
        )
        return (raw.get("dt", ""), raw.get("media", "")) if raw else ("", "")
    except PlaywrightError:
        log.debug("Failed to read story fingerprint", exc_info=True)
        return ("", "")


def story_fingerprint_changed(
    prev_fp: tuple[str, str], now_fp: tuple[str, str]
) -> bool:
    """Return True when the active story slide's timestamp or media src has changed."""
    prev_dt, prev_media = prev_fp
    now_dt, now_media = now_fp
    if not now_dt and not now_media:
        return False
    if prev_dt and now_dt:
        if now_dt != prev_dt:
            return True
        return bool(prev_media and now_media and now_media != prev_media)
    if prev_media and now_media and now_media != prev_media:
        return True
    if not prev_dt and now_dt and (not prev_media or now_media != prev_media):
        return True
    return False


def wait_for_story_advance(
    page: Any,
    current_url: str,
    prev_fingerprint: tuple[str, str],
    return_url_norm: str | None,
    timeout_s: float,
    poll_s: float = 0.05,
    fingerprint_poll_s: float = 0.35,
) -> tuple[str, str]:
    """Wait until the story advances ('next'), exits the viewer ('exited'), or times out ('timeout').

    Polls page.url rapidly (poll_s) so URL transitions are detected quickly for short
    stories, while throttling DOM fingerprint checks to fingerprint_poll_s when the URL
    has not changed.
    """
    current_norm = normalize_url(current_url)
    deadline = time.monotonic() + timeout_s
    fp_interval = max(poll_s, fingerprint_poll_s) if poll_s >= 0.05 else poll_s
    next_fp_check = 0.0
    while time.monotonic() < deadline:
        if getattr(page, "is_closed", lambda: False)():
            raise RuntimeError("Chrome story tab was closed.")
        now = time.monotonic()
        now_url = page.url
        now_norm = normalize_url(now_url)
        if classify_url(now_url) != "story" or (
            return_url_norm is not None and now_norm == return_url_norm
        ):
            return "exited", now_url
        if now_norm != current_norm:
            return "next", now_url
        if now >= next_fp_check:
            now_fp = read_story_fingerprint(page)
            if story_fingerprint_changed(prev_fingerprint, now_fp):
                return "next", now_url
            next_fp_check = now + fp_interval
        time.sleep(poll_s)
    return "timeout", page.url


def wait_for_story_advance_with_recovery(
    page: Any,
    current_url: str,
    prev_fingerprint: tuple[str, str],
    return_url_norm: str | None,
    *,
    stuck_timeout_s: float,
    recovery_wait_s: float = STUCK_RECOVERY_WAIT_SECONDS,
) -> tuple[str, str, bool]:
    """Wait for story advance; on timeout, signal Next/ArrowRight and wait recovery_wait_s.

    Returns (outcome, next_url, recovered_via_next).
    """
    outcome, next_url = wait_for_story_advance(
        page,
        current_url,
        prev_fingerprint,
        return_url_norm,
        timeout_s=stuck_timeout_s,
    )
    if outcome != "timeout":
        return outcome, next_url, False

    log.warning(
        "Story did not advance after %ds on %s; pressing Next/ArrowRight and waiting %.0fs.",
        int(stuck_timeout_s),
        current_url,
        recovery_wait_s,
    )
    advance_to_next_story(page)
    outcome, next_url = wait_for_story_advance(
        page,
        current_url,
        prev_fingerprint,
        return_url_norm,
        timeout_s=recovery_wait_s,
    )
    if outcome != "timeout":
        log.info("Story advanced after Next/ArrowRight (%s -> %s).", outcome, next_url)
        return outcome, next_url, True
    return "timeout", next_url, False


def wait_for_download_complete(
    page: Any,
    prev_toast_text: str,
    timeout_s: float,
    poll_s: float = 0.25,
    *,
    keep_paused: bool = False,
) -> tuple[ToastState | None, int | None]:
    """Wait until a new final Media Downloader toast appears (date_set, warning, or error).

    When keep_paused is True, checks the Play/Pause control on each poll tick:
    if Pause is shown ('playing'), pauses it again; if Play is shown ('paused'),
    leaves it untouched.
    """
    deadline = time.monotonic() + timeout_s
    saw_progress = False
    progress_expected: int | None = None
    while time.monotonic() < deadline:
        if getattr(page, "is_closed", lambda: False)():
            raise RuntimeError("Chrome story tab was closed.")
        toast = read_toast(page)
        if toast:
            if toast.kind == "progress":
                saw_progress = True
                parsed_expected = parse_progress_expected(toast.text)
                if parsed_expected is not None:
                    progress_expected = parsed_expected
            elif toast.kind in ("date_set", "warning", "error") and (
                saw_progress or toast.text != prev_toast_text
            ):
                return toast, progress_expected
        if (
            keep_paused
            and classify_url(getattr(page, "url", "")) == "story"
            and read_story_playback_state(page) == "playing"
        ):
            log.debug("Story started playing while waiting for download; pausing again")
            pause_story(page)
        time.sleep(poll_s)
    return None, progress_expected


def is_confirmed_ad_after_download_error(
    page: Any, toast: ToastState, story_url: str, fingerprint: tuple[str, str]
) -> bool:
    """Recheck the attempted slide when Instagram returns no source files."""
    if (
        toast.kind != "error"
        or "has no files instagram will return" not in toast.text.casefold()
    ):
        return False
    expected_url = normalize_url(story_url)
    if normalize_url(page.url) != expected_url or not is_story_ad(page):
        return False
    current_fingerprint = read_story_fingerprint(page)
    return normalize_url(page.url) == expected_url and not story_fingerprint_changed(
        fingerprint, current_fingerprint
    )


def wait_for_url_change(
    page: Any,
    current_url: str,
    timeout_s: float,
    poll_s: float = 0.05,
) -> str | None:
    """Wait until page.url differs from current_url. Returns the new URL or None on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        now_url = page.url
        if now_url != current_url:
            return now_url
        time.sleep(poll_s)
    return None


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
        cdp_port = resolve_cdp_port(args.cdp_port)
    except ValueError as err:
        log.error("%s", err)
        return 2

    env_url = os.environ.get("IG_URL", "").strip() or os.environ.get("URL", "").strip()
    start_url = (args.url or env_url or DEFAULT_START_URL).strip()
    start_kind = classify_url(start_url)
    if start_kind not in ("home", "profile", "story"):
        msg = f"Unsupported URL {start_url!r}; pass instagram.com, a user profile, or a /stories/... URL."
        log.error(msg)
        notify(f"❌ {msg}")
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

    keep_chrome_open = False
    interrupt_state = {"note": "Interrupted by user (Ctrl+C)."}
    prev_term_handler = None
    if hasattr(signal, "SIGTERM"):

        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            interrupt_state["note"] = "Terminated by signal (SIGTERM)."
            raise KeyboardInterrupt

        prev_term_handler = signal.signal(signal.SIGTERM, _handle_sigterm)

    started_at = time.monotonic()
    saved_count = 0
    skipped_ads = 0
    total_saved_media = 0
    total_expected_media = 0
    stories_by_user: dict[str, list[dict[str, Any]]] = {}
    warnings: list[str] = []
    errors: list[str] = []
    mismatches: list[str] = []

    summary_state = {"finalized": False}

    def flush_summary(status: str, note: str = "") -> None:
        if status != "running":
            summary_state["finalized"] = True
        write_story_summary(
            args.summary_file,
            status=status,
            target_url=start_url,
            stories_by_user=stories_by_user,
            total_stories=saved_count,
            total_saved_media=total_saved_media,
            total_expected_media=total_expected_media,
            warnings_count=len(warnings),
            errors_count=len(errors),
            mismatches_count=len(mismatches),
            note=note,
            skipped_ads=skipped_ads,
            elapsed_seconds=int(time.monotonic() - started_at),
        )

    def advance_past_ad(page: Any, story_url: str, return_url: str | None) -> None:
        nonlocal skipped_ads
        log.info("Skipping ad story (%d): %s", skipped_ads + 1, story_url)
        if skip_story_ad(page, story_url, return_url) == "timeout":
            raise RuntimeError(
                "Instagram stayed on an ad after two attempts to advance."
            )
        skipped_ads += 1
        flush_summary("running")

    flush_summary("running")

    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.connect_over_cdp(cdp_url)
                context = (
                    browser.contexts[0] if browser.contexts else browser.new_context()
                )

                def on_console(msg: Any) -> None:
                    try:
                        txt = msg.text
                        url = msg.page.url if msg.page else ""
                        if "mediadownloader" in txt.lower():
                            log.info("[browser:%s] %s (%s)", msg.type, txt, url)
                        else:
                            browser_log.info("[browser:%s] %s (%s)", msg.type, txt, url)
                    except PlaywrightError:
                        log.debug(
                            "Failed to capture browser console message", exc_info=True
                        )

                def on_weberror(err: Any) -> None:
                    try:
                        url = err.page.url if err.page else ""
                        browser_log.error("[weberror] %s (%s)", err.error, url)
                    except PlaywrightError:
                        log.debug("Failed to capture browser weberror", exc_info=True)

                context.on("console", on_console)
                context.on("weberror", on_weberror)

                restore_default_download_behavior(browser)

                ext_dir = (
                    None
                    if args.no_load_extension
                    else extension_directory(args.extension_dir, DEFAULT_EXT_DIR)
                )
            except PlaywrightError as err:
                msg = f"Chrome/extension setup failed: {err}"
                log.error(msg)
                notify(f"❌ {msg}")
                return 2

            page = next(
                (p for p in context.pages if "instagram.com" in (p.url or "")),
                None,
            )
            if page is None:
                page = (
                    next(
                        (
                            p
                            for p in context.pages
                            if p.url in ("about:blank", "chrome://newtab/", "")
                        ),
                        None,
                    )
                    or context.new_page()
                )

            ext_ok, ext_msg = verify_media_downloader_extension(
                context, ext_dir, reload_extension=args.reload_chrome_extension
            )
            if not ext_ok:
                flush_summary("error", note=ext_msg)
                log.error(ext_msg)
                notify(f"❌ {ext_msg}")
                return 2
            log.info(ext_msg)

            log.info("Opening %s", start_url)
            try:
                resp = page.goto(
                    start_url, wait_until="domcontentloaded", timeout=30000
                )
            except (PlaywrightTimeoutError, PlaywrightError) as err:
                msg = f"Failed to load {start_url}: {err}"
                log.error(msg)
                notify(f"❌ {msg}")
                return 1

            if resp is not None and resp.status >= 400:
                msg = f"Instagram page {start_url} returned HTTP {resp.status}. Please check manually."
                log.error(msg)
                notify(f"❌ {msg}")
                return 1

            try:
                page.bring_to_front()
            except PlaywrightError:
                log.debug("Could not bring tab to front", exc_info=True)

            if classify_url(page.url) == "login":
                keep_chrome_open = True
                msg = "Instagram login required in Chrome; please log in manually and re-run."
                log.error(msg)
                notify(f"⚠️ {msg}")
                return 2

            page_err = read_page_error(page)
            if page_err:
                msg = f"Instagram page error on {page.url}: '{page_err}'. Please check manually."
                log.error(msg)
                notify(f"❌ {msg}")
                return 1

            if start_kind == "home":
                try:
                    page.locator(STORY_TRAY_SELECTOR).first.wait_for(
                        state="visible", timeout=20000
                    )
                except PlaywrightTimeoutError:
                    if classify_url(page.url) == "login":
                        keep_chrome_open = True
                        msg = "Instagram login required in Chrome; please log in manually and re-run."
                        log.error(msg)
                        notify(f"⚠️ {msg}")
                        return 2
                    page_err = read_page_error(page)
                    if page_err:
                        msg = f"Instagram page failed to load ({page_err}). Please check manually."
                        log.error(msg)
                        notify(f"❌ {msg}")
                        return 1
                    msg = "No Instagram stories found in the story tray."
                    log.info(msg)
                    notify(f"ℹ️ {msg}")
                    return 0

                tray_buttons = page.locator(STORY_TRAY_SELECTOR)
                count = tray_buttons.count()
                labels = [
                    tray_buttons.nth(i).get_attribute("aria-label") or ""
                    for i in range(count)
                ]
                pick = pick_story_index(labels, include_seen=args.include_seen)
                if pick is None:
                    msg = "All visible Instagram stories are already marked seen; nothing to download."
                    log.info(msg)
                    notify(f"✅ {msg}")
                    return 0

                log.info("Clicking first story [%d]: %s", pick, labels[pick])
                tray_buttons.nth(pick).click()

                story_url = wait_for_url_change(page, start_url, timeout_s=20.0)
                if not story_url or classify_url(story_url) != "story":
                    msg = f"Failed to open story viewer (current URL: {page.url}). Please check manually."
                    log.error(msg)
                    notify(f"⚠️ {msg}")
                    return 1
            elif start_kind == "profile":
                try:
                    avatar = page.locator(PROFILE_AVATAR_SELECTOR).first
                    avatar.wait_for(state="visible", timeout=20000)
                except PlaywrightTimeoutError:
                    page_err = read_page_error(page)
                    detail = f" ({page_err})" if page_err else ""
                    msg = f"Could not find profile avatar on {start_url}{detail}. Please check manually."
                    log.error(msg)
                    notify(f"❌ {msg}")
                    return 1

                profile_url = page.url
                log.info("Clicking profile avatar to open stories on %s", profile_url)
                avatar.click()
                story_url = wait_for_url_change(page, profile_url, timeout_s=10.0)
                if not story_url or classify_url(story_url) != "story":
                    msg = f"No active stories available on {start_url}."
                    log.info(msg)
                    notify(f"ℹ️ {msg}")
                    return 0
            else:
                # Direct /stories/... URL: click "View story" interstitial if Instagram shows one
                view_btn = page.locator(VIEW_STORY_SELECTOR).first
                try:
                    view_btn.wait_for(state="visible", timeout=3000)
                    log.info("Clicking 'View story' prompt")
                    view_btn.click()
                except PlaywrightTimeoutError:
                    log.debug("No 'View story' prompt shown")

            return_url_norm = (
                normalize_url(start_url) if start_kind != "story" else None
            )

            while True:
                current_url = page.url
                kind = classify_url(current_url)
                returned_home_or_start = kind != "story" or (
                    return_url_norm is not None
                    and normalize_url(current_url) == return_url_norm
                )
                if returned_home_or_start:
                    elapsed = int(time.monotonic() - started_at)
                    target_label = (
                        start_url
                        if normalize_url(start_url) != normalize_url(DEFAULT_START_URL)
                        else "Instagram"
                    )
                    verb = "visited (dry-run)" if args.dry_run else "downloaded"
                    has_mismatch = total_saved_media != total_expected_media or bool(
                        mismatches
                    )
                    if has_mismatch:
                        summary = (
                            f"⚠️ Stories finished with media count mismatch for {target_label} — "
                            f"{saved_count} story/stories across {len(stories_by_user)} user(s), "
                            f"{total_saved_media} media {verb} (expected {total_expected_media}) in {elapsed}s"
                        )
                    else:
                        outcome_label = (
                            "⚠️ Stories finished with errors"
                            if errors
                            else "✅ Stories finished"
                        )
                        summary = (
                            f"{outcome_label} for {target_label}. "
                            f"({saved_count} story/stories across {len(stories_by_user)} user(s), "
                            f"{total_saved_media} media {verb} in {elapsed}s"
                        )
                    if warnings:
                        summary += f", {len(warnings)} warning(s)"
                    if errors:
                        summary += f", {len(errors)} error(s)"
                    if not has_mismatch:
                        summary += ")"
                    flush_summary(
                        "completed_with_issues"
                        if (errors or has_mismatch)
                        else "completed"
                    )
                    log.info(summary)
                    notify(summary)
                    return 1 if (errors or has_mismatch) else 0

                paused = False
                paused_at: float | None = None
                if not args.dry_run:
                    # 1. Pause playback immediately upon entering a story URL so short
                    #    stories (<= 2s) do not auto-advance while header/ad sync runs.
                    paused = pause_story_on_entry(page)
                    paused_at = time.monotonic()
                    if paused:
                        log.info(
                            "Paused story immediately; checking slide before downloading"
                        )
                    else:
                        log.warning(
                            "Could not confirm story paused; waiting %.0fs before downloading",
                            PRE_DOWNLOAD_SETTLE_SECONDS,
                        )
                    if classify_url(page.url) != "story" or normalize_url(
                        page.url
                    ) != normalize_url(current_url):
                        continue

                if is_story_ad(page):
                    if classify_url(page.url) != "story" or normalize_url(
                        page.url
                    ) != normalize_url(current_url):
                        continue
                    advance_past_ad(page, current_url, return_url_norm)
                    continue

                if not args.dry_run:
                    remaining_settle = (
                        PRE_DOWNLOAD_SETTLE_SECONDS - (time.monotonic() - paused_at)
                        if paused_at is not None
                        else PRE_DOWNLOAD_SETTLE_SECONDS
                    )
                    if not settle_while_paused(page, current_url, remaining_settle):
                        continue
                    if is_story_ad(page):
                        if classify_url(page.url) != "story" or normalize_url(
                            page.url
                        ) != normalize_url(current_url):
                            continue
                        advance_past_ad(page, current_url, return_url_norm)
                        continue

                btn = page.locator(STORY_BTN_SELECTOR).first
                try:
                    btn.wait_for(state="visible", timeout=15000)
                except PlaywrightTimeoutError:
                    if classify_url(page.url) != "story":
                        continue
                    if is_story_ad(page):
                        continue
                    page_err = read_page_error(page)
                    detail = f" ({page_err})" if page_err else ""
                    msg = (
                        f"⚠️ Media Downloader button did not appear on {current_url}{detail}. "
                        "Please check manually."
                    )
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(msg)
                    return 1

                # Refresh current_url and capture active slide fingerprint (dt, media_src)
                # so slide transitions are detected even when the URL stays /stories/<user>/.
                current_url = page.url
                slide_fp = read_story_fingerprint(page)
                if slide_fp == ("", ""):
                    fp_deadline = time.monotonic() + 1.5
                    while slide_fp == ("", "") and time.monotonic() < fp_deadline:
                        time.sleep(0.2)
                        slide_fp = read_story_fingerprint(page)

                if is_story_ad(page):
                    continue

                if slide_fp[0]:
                    log.info("Processing story: %s (ts=%s)", current_url, slide_fp[0])
                else:
                    log.info("Processing story: %s", current_url)

                story_user = extract_story_username(current_url)
                if args.dry_run:
                    saved_count += 1
                    total_saved_media += 1
                    total_expected_media += 1
                    stories_by_user.setdefault(story_user, []).append(
                        {
                            "url": current_url,
                            "status": "dry-run",
                            "saved": 1,
                            "expected": 1,
                            "mismatch": False,
                            "detail": "",
                        }
                    )
                    flush_summary("running")
                    log.info(
                        "[dry-run] Would pause, wait %.0fs, click download, wait for date-set toast, and resume on %s",
                        PRE_DOWNLOAD_SETTLE_SECONDS,
                        current_url,
                    )
                else:
                    prev_toast = read_toast(page)
                    prev_text = prev_toast.text if prev_toast else ""

                    # 2. Click Media Downloader download button
                    btn.click()
                    log.info("Clicked download; waiting for completion toast")

                    # 3. Wait for toast confirming save + date set (or warning/error),
                    #    keeping playback paused if Instagram resumes while downloading.
                    toast, progress_expected = wait_for_download_complete(
                        page,
                        prev_text,
                        timeout_s=args.stuck_timeout,
                        keep_paused=True,
                    )
                    if toast is None:
                        msg = (
                            f"⚠️ Stuck waiting for download/date-set toast for {int(args.stuck_timeout)}s "
                            f"on {current_url}. Please check manually."
                        )
                        flush_summary("error", note=msg)
                        log.error(msg)
                        notify(msg)
                        return 1

                    if is_confirmed_ad_after_download_error(
                        page, toast, current_url, slide_fp
                    ):
                        log.info(
                            "Media Downloader returned no files for the confirmed ad."
                        )
                        advance_past_ad(page, current_url, return_url_norm)
                        continue

                    log.info("Toast [%s]: %s", toast.kind, toast.text)
                    item_saved, item_expected = parse_toast_counts(
                        toast.text, toast.kind, progress_expected
                    )
                    item_mismatch = item_saved != item_expected
                    total_saved_media += item_saved
                    total_expected_media += item_expected

                    if toast.kind == "date_set":
                        saved_count += 1
                        item_status = "ok"
                        item_detail = ""
                    elif toast.kind == "warning":
                        saved_count += 1
                        item_status = "warning"
                        item_detail = toast.text
                        warnings.append(f"{current_url}: {toast.text}")
                        notify(
                            f"⚠️ Downloaded with warning on {current_url}: {toast.text}"
                        )
                    else:
                        item_status = "error"
                        item_detail = toast.text
                        errors.append(f"{current_url}: {toast.text}")
                        notify(f"❌ Download failed on {current_url}: {toast.text}")

                    if item_mismatch:
                        mismatch_msg = (
                            f"⚠️ Media count mismatch on {current_url}: "
                            f"downloaded {item_saved} of {item_expected} expected ({toast.text})"
                        )
                        mismatches.append(mismatch_msg)
                        log.warning(mismatch_msg)
                        notify(mismatch_msg)

                    stories_by_user.setdefault(story_user, []).append(
                        {
                            "url": current_url,
                            "status": item_status,
                            "saved": item_saved,
                            "expected": item_expected,
                            "mismatch": item_mismatch,
                            "detail": item_detail,
                        }
                    )
                    flush_summary("running")

                    # Refresh fingerprint while still paused so any initial slide
                    # hydration doesn't look like a slide advance right after resume.
                    if paused:
                        post_fp = read_story_fingerprint(page)
                        if post_fp != ("", ""):
                            slide_fp = post_fp
                        current_url = page.url

                    # 4. Resume playback idempotently via Play button (fallback: Space)
                    resumed = resume_story(page)
                    if resumed:
                        log.info("Resumed story; waiting for next story")
                    else:
                        log.warning(
                            "Could not confirm story resumed; waiting for next story"
                        )

                # 5. Wait for story to advance (URL or slide fingerprint) or exit viewer.
                #    If stuck_timeout elapses (e.g. stories longer than 5 minutes or a stalled
                #    player), press Next/ArrowRight and wait 3s before declaring stuck.
                outcome, _next_url, _recovered = wait_for_story_advance_with_recovery(
                    page,
                    current_url,
                    slide_fp,
                    return_url_norm,
                    stuck_timeout_s=args.stuck_timeout,
                )
                if outcome == "timeout":
                    page_err = read_page_error(page)
                    detail = f" ({page_err})" if page_err else ""
                    msg = (
                        f"⚠️ Instagram story did not advance for {int(args.stuck_timeout)}s "
                        f"and stayed stuck after Next/ArrowRight ({int(STUCK_RECOVERY_WAIT_SECONDS)}s) "
                        f"on {current_url}{detail}. Please check manually."
                    )
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(msg)
                    return 1
    except KeyboardInterrupt:
        flush_summary("interrupted", note=interrupt_state["note"])
        log.info(interrupt_state["note"])
        return 130
    except (PlaywrightError, OSError, RuntimeError) as err:
        flush_summary("error", note=f"{type(err).__name__}: {err}")
        log.exception("Unexpected error during story automation")
        notify(
            f"❌ Instagram story automation stopped with an error: {type(err).__name__}: {err}"
        )
        return 1
    finally:
        if not summary_state["finalized"]:
            try:
                flush_summary("interrupted", note=interrupt_state["note"])
            except OSError:
                pass
        if prev_term_handler is not None and hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, prev_term_handler)
        if not keep_chrome_open:
            close_launched_chrome(chrome_proc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Auto-download Instagram stories via Media Downloader and notify Discord."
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
        help=(
            "Starting Instagram URL (overrides IG_URL in .env; defaults to "
            "https://www.instagram.com/). Supports home, user profile, or /stories/... URLs."
        ),
    )
    parser.add_argument(
        "--webhook-url",
        default=None,
        help="Discord webhook URL (overrides IG_DISCORD_WEBHOOK_URL in .env; leave empty to disable).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Walk through stories and log actions without clicking download or posting to Discord.",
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
        "--include-seen",
        action="store_true",
        help="Start from the very first story tile even if already marked seen.",
    )
    parser.add_argument(
        "--stuck-timeout",
        type=float,
        default=300.0,
        help="Seconds without a URL/toast change before alerting Discord and exiting (default: 300).",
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
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_file, verbose=args.verbose)
    log.info("Session log: %s", args.log_file)
    return run_automation(args)


if __name__ == "__main__":
    sys.exit(main())
