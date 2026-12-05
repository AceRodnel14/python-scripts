#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "playwright==1.64.1",
# ]
# ///
"""Automate downloading Instagram profile highlights via Media Downloader.

Supports two targets (--url or URL in .env):
  1. Profile URL (https://www.instagram.com/<user>/):
     Dynamically discovers all highlights on the profile (paginating the highlight
     carousel with the Next button) and downloads every slide of each highlight.
  2. Specific highlight URL (https://www.instagram.com/stories/highlights/<id>/):
     Downloads only the slides in that highlight.

For each slide: clicks Media Downloader's download button, pauses playback (Space),
waits for the terminal toast confirming save + date set, resumes playback (Space),
and waits for the next slide (tracked via time[datetime] + active media src) or for
the highlight to finish (URL exits /stories/highlights/<id>/).

Writes an always-overwritten log file (ig_profile_highlights_auto.log) and an
incrementally-updated plain-text summary (ig_profile_highlights_auto_summary.txt)
grouped per highlight, and sends Discord webhook notifications on completion,
warnings, media-count mismatches, errors, stuck slides, or login redirects.

Usage:
    uv run chrome_extension_media_downloader/ig_highlights_auto.py --url https://www.instagram.com/<user>/
    uv run chrome_extension_media_downloader/ig_highlights_auto.py --url https://www.instagram.com/stories/highlights/<id>/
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

log = logging.getLogger("ig_highlights_auto")
browser_log = logging.getLogger("ig_highlights_auto.browser")

CDP_HOST_DEFAULT = "127.0.0.1"
CDP_PORT_DEFAULT = 9222
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = SCRIPT_DIR / ".env"
DEFAULT_LOG_FILE = SCRIPT_DIR / "ig_highlights_auto.log"
DEFAULT_SUMMARY_FILE = SCRIPT_DIR / "ig_highlights_auto_summary.txt"
DEFAULT_PROFILE_DIR = Path.home() / ".mediadownloader-chrome-profile"
DEFAULT_EXT_DIR = SCRIPT_DIR.parent

STORY_BTN_SELECTOR = '.md-download-btn[data-md-kind="story"]'
VIEW_STORY_SELECTOR = (
    'button:has-text("View story"), div[role="button"]:has-text("View story")'
)
NEXT_CAROUSEL_SELECTOR = 'button[aria-label="Next"]'

LOGIN_RE = re.compile(r"/(accounts/login|challenge|login)\b", re.IGNORECASE)
HIGHLIGHT_ID_RE = re.compile(r"/stories/highlights/(\d+)")
DOWNLOADING_COUNT_RE = re.compile(r"Downloading\s+(\d+)\s+files?", re.IGNORECASE)
SAVED_OF_RE = re.compile(r"Saved\s+(\d+)\s+of\s+(\d+)\s+files?", re.IGNORECASE)
ONLY_OF_RE = re.compile(r"Only\s+(\d+)\s+of\s+(\d+)\s+files?\s+saved", re.IGNORECASE)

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
        "about",
        "legal",
        "developer",
    }
)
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
class HighlightTarget:
    highlight_id: str
    url: str
    title: str


def extract_highlight_id(url: str) -> str | None:
    """Extract the numeric highlight ID from /stories/highlights/<id>/."""
    if not url:
        return None
    m = HIGHLIGHT_ID_RE.search(urllib.parse.urlsplit(url).path)
    return m.group(1) if m else None


def classify_target_url(url: str) -> tuple[str, str | None, str]:
    """Classify input URL as ('profile', username, normalized_url), ('highlight', id, normalized_url), or ('other', None, url)."""
    if not url:
        return "other", None, ""
    parsed = urllib.parse.urlsplit(url.strip())
    host = parsed.netloc.lower()
    if "instagram.com" not in host:
        return "other", None, url
    if LOGIN_RE.search(parsed.path):
        return "other", None, url
    scheme = (parsed.scheme or "https").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 3 and parts[0] == "stories" and parts[1] == "highlights":
        hid = parts[2]
        if hid.isdigit():
            return "highlight", hid, f"{scheme}://{host}/stories/highlights/{hid}/"
    if len(parts) == 1 and parts[0].lower() not in RESERVED_PATHS:
        return "profile", parts[0], f"{scheme}://{host}/{parts[0]}/"
    return "other", None, url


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
            "User-Agent": "ig-highlights-auto/1.0",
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


def write_highlights_summary(
    summary_file: Path,
    *,
    status: str,
    target_url: str,
    highlights_completed: int,
    total_highlights: int,
    total_slides: int,
    total_saved_media: int,
    total_expected_media: int,
    warnings_count: int,
    errors_count: int,
    mismatches_count: int,
    slides_by_highlight: dict[str, dict[str, Any]],
    note: str = "",
    elapsed_seconds: int | None = None,
) -> None:
    """Atomically write the plain-text highlights summary file."""
    summary_file.parent.mkdir(parents=True, exist_ok=True)
    match_label = (
        "MATCH"
        if total_saved_media == total_expected_media and mismatches_count == 0
        else "MISMATCH"
    )
    lines = [
        f"Status: {status}",
        f"Target: {target_url}",
        f"Highlights completed: {highlights_completed}/{total_highlights}",
        f"Total slides downloaded: {total_slides}",
        f"Total media expected: {total_expected_media}",
        f"Total media downloaded: {total_saved_media} ({match_label})",
        f"Warnings: {warnings_count} | Errors: {errors_count} | Mismatches: {mismatches_count}",
    ]
    if note:
        lines.append(f"Note: {note}")
    lines.append("")
    lines.append("Highlights:")
    if not slides_by_highlight:
        lines.append("  (none yet)")
    else:
        for hid, info in slides_by_highlight.items():
            title = info["title"] or hid
            entries = info["slides"]
            lines.append(f"- {title} ({info['url']}) — {len(entries)} slide(s):")
            for entry in entries:
                flag = " [MISMATCH]" if entry["mismatch"] else ""
                detail = f" — {entry['detail']}" if entry["detail"] else ""
                ts = f" ({entry['timestamp']})" if entry["timestamp"] else ""
                lines.append(
                    f"  - Slide {entry['index']}{ts} [{entry['status']}] "
                    f"media: {entry['saved']}/{entry['expected']}{flag}{detail}"
                )
    status_line = f"  Status: {status}"
    if elapsed_seconds is not None:
        status_line += f" (elapsed: {format_duration(elapsed_seconds)})"
    hl_noun = "highlight" if total_highlights == 1 else "highlights"
    lines.extend(
        [
            "",
            "Summary:",
            status_line,
            (
                f"  Downloaded: {highlights_completed}/{total_highlights} {hl_noun}, "
                f"{pluralize(total_slides, 'slide')}, "
                f"{pluralize(total_saved_media, 'media file')} "
                f"(expected {total_expected_media} — {match_label})"
            ),
        ]
    )
    if slides_by_highlight:
        lines.append("  Per highlight:")
        for hid, info in slides_by_highlight.items():
            title = info["title"] or hid
            entries = info["slides"]
            hl_downloaded = sum(1 for e in entries if e.get("status") != "error")
            hl_media = sum(int(e.get("saved", 0)) for e in entries)
            hl_failed = sum(1 for e in entries if e.get("status") == "error")
            failed_note = f", {hl_failed} failed" if hl_failed > 0 else ""
            lines.append(
                f"    - {title}: {pluralize(hl_downloaded, 'slide')}, "
                f"{pluralize(hl_media, 'media file')}{failed_note}"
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
    except Exception as err:  # noqa: BLE001 - Playwright/CDP error classes vary across transports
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


def blur_active_element(page: Any) -> None:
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


def pause_story(page: Any) -> None:
    """Pause the current highlight slide idempotently via Pause button (fallback: Space)."""
    from playwright.sync_api import Error as PlaywrightError

    pause_icon = page.locator('svg[aria-label="Pause"]').first
    try:
        if pause_icon.count() > 0 and pause_icon.is_visible():
            pause_icon.click(timeout=3000)
            return
    except PlaywrightError:
        log.debug("Pause icon click failed; falling back to Space", exc_info=True)
    play_icon = page.locator('svg[aria-label="Play"]').first
    try:
        if play_icon.count() > 0 and play_icon.is_visible():
            return  # Already paused
    except PlaywrightError:
        pass
    press_space(page)


def resume_story(page: Any) -> None:
    """Resume the current highlight slide idempotently via Play button (fallback: Space)."""
    from playwright.sync_api import Error as PlaywrightError

    play_icon = page.locator('svg[aria-label="Play"]').first
    try:
        if play_icon.count() > 0 and play_icon.is_visible():
            play_icon.click(timeout=3000)
            return
    except PlaywrightError:
        log.debug("Play icon click failed; falling back to Space", exc_info=True)
    pause_icon = page.locator('svg[aria-label="Pause"]').first
    try:
        if pause_icon.count() > 0 and pause_icon.is_visible():
            return  # Already playing
    except PlaywrightError:
        pass
    press_space(page)


def discover_profile_highlights(
    page: Any, max_clicks: int = 50
) -> list[HighlightTarget]:
    """Collect all highlight links on a profile page by paginating the highlight carousel."""
    from playwright.sync_api import Error as PlaywrightError

    found: dict[str, HighlightTarget] = {}
    order: list[str] = []

    def harvest() -> None:
        raw = page.evaluate(
            """() => [...document.querySelectorAll('a[href*="/stories/highlights/"]')].map(a => ({
                href: a.getAttribute("href") || "",
                text: (a.innerText || "").trim(),
                aria: a.getAttribute("aria-label") || "",
            }))"""
        )
        for item in raw or []:
            hid = extract_highlight_id(item["href"])
            if not hid or hid in found:
                continue
            title = item["text"] or re.sub(
                r"^View\s+|\s+highlight$", "", item["aria"], flags=re.IGNORECASE
            )
            found[hid] = HighlightTarget(
                highlight_id=hid,
                url=f"https://www.instagram.com/stories/highlights/{hid}/",
                title=title.strip() or hid,
            )
            order.append(hid)

    harvest()
    for _ in range(max_clicks):
        nxt = page.locator(NEXT_CAROUSEL_SELECTOR).first
        try:
            if nxt.count() == 0 or not nxt.is_visible():
                break
            nxt.click(timeout=3000)
        except PlaywrightError:
            break
        time.sleep(0.75)
        harvest()

    return [found[hid] for hid in order]


def read_slide_fingerprint(page: Any) -> tuple[str, str]:
    """Return (time_datetime, active_media_src) identifying the currently displayed highlight slide."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        raw = page.evaluate(
            """() => {
                const t = document.querySelector("time");
                const dt = t ? (t.getAttribute("datetime") || "") : "";
                const vid = document.querySelector("video");
                if (vid && (vid.currentSrc || vid.src)) {
                    return { dt, media: vid.currentSrc || vid.src };
                }
                const imgs = [...document.querySelectorAll("section img, main img")]
                    .filter(i => {
                        const r = i.getBoundingClientRect();
                        return r.width > 150 && r.height > 150;
                    });
                const media = imgs.length ? (imgs[0].currentSrc || imgs[0].src || "") : "";
                return { dt, media };
            }"""
        )
        return (raw.get("dt", ""), raw.get("media", "")) if raw else ("", "")
    except PlaywrightError:
        return ("", "")


def wait_for_slide_advance_or_exit(
    page: Any,
    highlight_id: str,
    prev_fingerprint: tuple[str, str],
    timeout_s: float,
    poll_s: float = 0.35,
) -> str:
    """Wait until either the slide changes ('next'), highlight ends ('exited'), or timeout ('timeout')."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if extract_highlight_id(page.url) != highlight_id:
            return "exited"
        now_fp = read_slide_fingerprint(page)
        if now_fp != ("", "") and now_fp != prev_fingerprint:
            return "next"
        time.sleep(poll_s)
    return "timeout"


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
    raw_url = (args.url or env_url).strip()
    if not raw_url:
        msg = (
            "No target URL provided. Pass --url https://www.instagram.com/<user>/ "
            "or https://www.instagram.com/stories/highlights/<id>/ (or set IG_URL in .env)."
        )
        log.error(msg)
        return 2

    target_kind, target_id, target_url = classify_target_url(raw_url)
    if target_kind not in ("profile", "highlight") or not target_id:
        msg = (
            f"Unsupported highlights URL {raw_url!r}; expected "
            "https://www.instagram.com/<user>/ or https://www.instagram.com/stories/highlights/<id>/"
        )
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
    highlights: list[HighlightTarget] = []
    highlights_completed = 0
    total_slides = 0
    total_saved_media = 0
    total_expected_media = 0
    slides_by_highlight: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    errors: list[str] = []
    mismatches: list[str] = []

    summary_state = {"finalized": False}

    def flush_summary(status: str, note: str = "") -> None:
        if status != "running":
            summary_state["finalized"] = True
        write_highlights_summary(
            args.summary_file,
            status=status,
            target_url=target_url,
            highlights_completed=highlights_completed,
            total_highlights=len(highlights),
            total_slides=total_slides,
            total_saved_media=total_saved_media,
            total_expected_media=total_expected_media,
            warnings_count=len(warnings),
            errors_count=len(errors),
            mismatches_count=len(mismatches),
            slides_by_highlight=slides_by_highlight,
            note=note,
            elapsed_seconds=int(time.monotonic() - started_at),
        )

    flush_summary("running")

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
                        else DEFAULT_EXT_DIR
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
                        log.debug(
                            "Failed to capture browser console message", exc_info=True
                        )

                def _on_weberror(err: Any) -> None:
                    browser_log.error("[pageerror] %s", err.error)

                context.on("console", _on_console)
                context.on("weberror", _on_weberror)
            except (PlaywrightError, OSError, RuntimeError) as err:
                msg = f"Failed to connect to Chrome or initialize browser page: {err}"
                flush_summary("error", note=msg)
                log.error(msg)
                notify(
                    f"❌ Instagram highlights automation failed before starting: {msg}"
                )
                return 2

            ext_ok, ext_msg = verify_media_downloader_extension(context)
            if not ext_ok:
                flush_summary("error", note=ext_msg)
                log.error(ext_msg)
                notify(f"❌ {ext_msg}")
                return 2
            log.info(ext_msg)

            if target_kind == "profile":
                log.info("Opening profile %s to discover highlights", target_url)
                try:
                    response = page.goto(
                        target_url, wait_until="domcontentloaded", timeout=30000
                    )
                except (PlaywrightTimeoutError, PlaywrightError) as err:
                    msg = f"Failed to load {target_url}: {err}"
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"❌ Instagram page failed to load: {msg}")
                    return 1

                if response is not None and response.status >= 400:
                    msg = f"HTTP {response.status} loading {target_url}"
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"❌ Instagram page failed to load: {msg}")
                    return 1

                time.sleep(3.5)

                if LOGIN_RE.search(page.url):
                    keep_chrome_open = True
                    msg = f"Instagram redirected to login ({page.url}). Please log in manually in Chrome."
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"⚠️ {msg}")
                    return 2

                page_err = read_page_error(page)
                if page_err:
                    msg = f"Instagram error on {page.url}: {page_err}"
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"❌ {msg}")
                    return 1

                highlights = discover_profile_highlights(page)
                if not highlights:
                    msg = f"No highlights found on {target_url}."
                    flush_summary("completed", note=msg)
                    log.info(msg)
                    notify(f"ℹ️ {msg}")
                    return 0

                log.info(
                    "Discovered %d highlight(s) on @%s: %s",
                    len(highlights),
                    target_id,
                    ", ".join(f"{h.title} ({h.highlight_id})" for h in highlights),
                )
            else:
                highlights = [
                    HighlightTarget(
                        highlight_id=target_id,
                        url=target_url,
                        title=target_id,
                    )
                ]

            flush_summary("running")

            for hl_idx, hl in enumerate(highlights, start=1):
                log.info(
                    "Highlight %d/%d: %s (%s)",
                    hl_idx,
                    len(highlights),
                    hl.title,
                    hl.url,
                )
                slides_by_highlight.setdefault(
                    hl.highlight_id,
                    {"title": hl.title, "url": hl.url, "slides": []},
                )
                flush_summary("running")

                try:
                    response = page.goto(
                        hl.url, wait_until="domcontentloaded", timeout=30000
                    )
                except (PlaywrightTimeoutError, PlaywrightError) as err:
                    msg = f"Failed to load highlight {hl.url}: {err}"
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"❌ {msg}")
                    return 1

                if response is not None and response.status >= 400:
                    msg = f"HTTP {response.status} loading highlight {hl.url}"
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"❌ {msg}")
                    return 1

                time.sleep(2.5)

                if LOGIN_RE.search(page.url):
                    keep_chrome_open = True
                    msg = f"Instagram redirected to login ({page.url}). Please log in manually in Chrome."
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"⚠️ {msg}")
                    return 2

                page_err = read_page_error(page)
                if page_err:
                    msg = f"Instagram error on {page.url}: {page_err}"
                    flush_summary("error", note=msg)
                    log.error(msg)
                    notify(f"❌ {msg}")
                    return 1

                view_btn = page.locator(VIEW_STORY_SELECTOR).first
                try:
                    view_btn.wait_for(state="visible", timeout=3500)
                    log.info("Clicking 'View story' prompt")
                    view_btn.click()
                    time.sleep(1.5)
                except PlaywrightTimeoutError:
                    log.debug("No 'View story' prompt shown")

                install_toast_observer(page)

                slide_idx = 0
                while extract_highlight_id(page.url) == hl.highlight_id:
                    slide_idx += 1
                    btn = page.locator(STORY_BTN_SELECTOR).first
                    try:
                        btn.wait_for(state="visible", timeout=15000)
                    except PlaywrightTimeoutError:
                        if extract_highlight_id(page.url) != hl.highlight_id:
                            break
                        page_err = read_page_error(page)
                        extra = f" ({page_err})" if page_err else ""
                        msg = (
                            f"⚠️ Media Downloader button did not appear on highlight "
                            f"{hl.title} ({hl.url}) slide {slide_idx}{extra}. Please check manually."
                        )
                        flush_summary("error", note=msg)
                        log.error(msg)
                        notify(msg)
                        return 1

                    # Wait briefly for slide metadata/media to populate.
                    fp = read_slide_fingerprint(page)
                    fp_deadline = time.monotonic() + 5.0
                    while fp == ("", "") and time.monotonic() < fp_deadline:
                        time.sleep(0.2)
                        fp = read_slide_fingerprint(page)

                    slide_ts = fp[0]
                    log.info(
                        "Highlight %d/%d (%s) — Slide %d (ts=%s)",
                        hl_idx,
                        len(highlights),
                        hl.title,
                        slide_idx,
                        slide_ts or "unknown",
                    )

                    if args.dry_run:
                        total_slides += 1
                        total_saved_media += 1
                        total_expected_media += 1
                        slides_by_highlight[hl.highlight_id]["slides"].append(
                            {
                                "index": slide_idx,
                                "timestamp": slide_ts,
                                "status": "dry-run",
                                "saved": 1,
                                "expected": 1,
                                "mismatch": False,
                                "detail": "",
                            }
                        )
                        flush_summary("running")
                        log.info(
                            "[dry-run] Would click download, pause, wait for toast, resume on %s slide %d",
                            hl.title,
                            slide_idx,
                        )
                        blur_active_element(page)
                        page.keyboard.press("ArrowRight")
                        time.sleep(0.6)
                        continue

                    before_seq = read_toast(page).seq
                    # 1. Click download button
                    btn.click()
                    # 2. Pause playback
                    time.sleep(0.15)
                    pause_story(page)
                    log.info("Clicked download and paused slide %d", slide_idx)

                    # 3. Wait for terminal toast
                    toast, progress_expected = wait_for_download_toast(
                        page, before_seq=before_seq, timeout_s=args.stuck_timeout
                    )
                    if toast is None:
                        page_err = read_page_error(page)
                        extra = f" (page shows: {page_err})" if page_err else ""
                        msg = (
                            f"⚠️ Stuck waiting {int(args.stuck_timeout)}s for download toast on "
                            f"highlight {hl.title} ({hl.url}) slide {slide_idx}{extra}. Please check manually."
                        )
                        flush_summary("error", note=msg)
                        log.error(msg)
                        notify(msg)
                        return 1

                    log.info("Toast [%s]: %s", toast.kind, toast.text)
                    item_saved, item_expected = parse_toast_counts(
                        toast.text, toast.kind, progress_expected
                    )
                    item_mismatch = item_saved != item_expected
                    total_saved_media += item_saved
                    total_expected_media += item_expected

                    if toast.kind == "date_set":
                        total_slides += 1
                        item_status = "ok"
                        item_detail = ""
                    elif toast.kind == "warning":
                        total_slides += 1
                        item_status = "warning"
                        item_detail = toast.text
                        warnings.append(f"{hl.url} slide {slide_idx}: {toast.text}")
                        notify(
                            f"⚠️ Downloaded with warning on highlight {hl.title} ({hl.url}) "
                            f"slide {slide_idx}: {toast.text}"
                        )
                    else:
                        item_status = "error"
                        item_detail = toast.text
                        errors.append(f"{hl.url} slide {slide_idx}: {toast.text}")
                        notify(
                            f"❌ Download failed on highlight {hl.title} ({hl.url}) "
                            f"slide {slide_idx}: {toast.text}"
                        )

                    if item_mismatch:
                        mismatch_msg = (
                            f"⚠️ Media count mismatch on highlight {hl.title} ({hl.url}) "
                            f"slide {slide_idx}: downloaded {item_saved} of {item_expected} expected ({toast.text})"
                        )
                        mismatches.append(mismatch_msg)
                        log.warning(mismatch_msg)
                        notify(mismatch_msg)

                    slides_by_highlight[hl.highlight_id]["slides"].append(
                        {
                            "index": slide_idx,
                            "timestamp": slide_ts,
                            "status": item_status,
                            "saved": item_saved,
                            "expected": item_expected,
                            "mismatch": item_mismatch,
                            "detail": item_detail,
                        }
                    )
                    flush_summary("running")

                    # 4. Resume playback and wait for next slide or highlight exit
                    resume_story(page)
                    log.info(
                        "Resumed playback; waiting for next slide or highlight end"
                    )
                    outcome = wait_for_slide_advance_or_exit(
                        page,
                        highlight_id=hl.highlight_id,
                        prev_fingerprint=fp,
                        timeout_s=args.stuck_timeout,
                    )
                    if outcome == "exited":
                        log.info(
                            "Highlight %d/%d (%s) finished after %d slide(s).",
                            hl_idx,
                            len(highlights),
                            hl.title,
                            slide_idx,
                        )
                        break
                    if outcome == "timeout":
                        page_err = read_page_error(page)
                        extra = f" ({page_err})" if page_err else ""
                        msg = (
                            f"⚠️ Highlight slide did not advance for {int(args.stuck_timeout)}s "
                            f"on {hl.title} ({hl.url}) slide {slide_idx}{extra}. Please check manually."
                        )
                        flush_summary("error", note=msg)
                        log.error(msg)
                        notify(msg)
                        return 1

                highlights_completed += 1
                flush_summary("running")
                if hl_idx < len(highlights):
                    time.sleep(1.5)

            elapsed = int(time.monotonic() - started_at)
            has_mismatch = total_saved_media != total_expected_media or bool(mismatches)
            if has_mismatch:
                summary = (
                    f"⚠️ Highlights finished with media count mismatch for {target_url} — "
                    f"{highlights_completed} highlight(s), {total_slides} slide(s), "
                    f"{total_saved_media} media downloaded (expected {total_expected_media}) in {elapsed}s."
                )
            else:
                summary = (
                    f"✅ All highlights downloaded for {target_url} — "
                    f"{highlights_completed} highlight(s), {total_slides} slide(s), "
                    f"{total_saved_media} media downloaded in {elapsed}s."
                )
            if warnings:
                summary += f" Warnings: {len(warnings)}."
            if errors:
                summary += f" Errors: {len(errors)}."
            flush_summary(
                "completed_with_issues" if (errors or has_mismatch) else "completed"
            )
            log.info(summary)
            notify(summary)
            return 0 if not (errors or has_mismatch) else 1
    except KeyboardInterrupt:
        flush_summary("interrupted", note=interrupt_state["note"])
        log.info(interrupt_state["note"])
        return 130
    except (PlaywrightError, OSError, RuntimeError) as err:
        flush_summary("error", note=f"{type(err).__name__}: {err}")
        log.exception("Unexpected error during highlights automation")
        notify(
            f"❌ Instagram highlights automation stopped with an error: {type(err).__name__}: {err}"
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
        description=(
            "Auto-download Instagram profile highlights (all highlights on a profile, "
            "or a single highlight URL) via Media Downloader and notify Discord."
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
        help=(
            "Target profile URL (https://www.instagram.com/<user>/) or specific highlight URL "
            "(https://www.instagram.com/stories/highlights/<id>/) — overrides IG_URL in .env."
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
        help="Walk through highlights and slides without clicking download or posting to Discord.",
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
    parser.add_argument(
        "--no-load-extension",
        action="store_true",
        help="Skip CDP Extensions.loadUnpacked (use the extension already installed in the profile).",
    )
    parser.add_argument(
        "--stuck-timeout",
        type=float,
        default=300.0,
        help="Seconds without a toast/slide change before alerting Discord and exiting (default: 300).",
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
        help=f"Plain-text summary file, overwritten each run and updated after every slide (default: {DEFAULT_SUMMARY_FILE}).",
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
