#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "textual>=1,<2",
# ]
# ///
"""Interactive Textual TUI for selective Instagram post/reel downloading.

Two-step workflow in a single visible Chrome window (editable CDP port, default 9225,
reusing the same Chrome profile so logins and Media Downloader stay intact):

  1. Select in Chrome OR Manual Add in TUI:
     - Click `+` / `✓` on post/reel tiles in Chrome, OR
     - Paste newline-separated post/reel URLs into the TUI's "Manual Add" box.
     Both save automatically into a git-ignored JSON list file under
     `chrome_extension_media_downloader/lists/<name>.json`.
  2. Batched Download: downloads pending URLs in batches of 5 (5-30s random delay
     between items, 5-10m random delay between batches) in the same Chrome window,
     with live log + summary panes, pause/resume, and Discord alerts.

Usage:
    uv run chrome_extension_media_downloader/ig_select.py
    uv run chrome_extension_media_downloader/ig_select.py --url https://www.instagram.com/<user>/ --cdp-port 9225
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from textual.app import App, ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Checkbox,
    Footer,
    Header,
    Input,
    Label,
    RadioButton,
    RadioSet,
    RichLog,
    Static,
    TextArea,
)

if __package__:
    from .extension_settings import add_reload_argument
else:
    from extension_settings import add_reload_argument


SCRIPT_DIR = Path(__file__).resolve().parent
WORKER_SCRIPT = SCRIPT_DIR / "ig_select_auto.py"
LOG_FILE = SCRIPT_DIR / "ig_select_auto.log"
SUMMARY_FILE = SCRIPT_DIR / "ig_select_auto_summary.txt"
DEFAULT_ENV_FILE = SCRIPT_DIR / ".env"
DEFAULT_STATE_DIR = SCRIPT_DIR / ".state"
DEFAULT_CONTROL_FILE = DEFAULT_STATE_DIR / "ig_select_control.json"
DEFAULT_LISTS_DIR = SCRIPT_DIR / "lists"
DEFAULT_PROFILE_DIR = Path.home() / ".mediadownloader-chrome-profile"
DEFAULT_CDP_PORT = 9225
DEFAULT_BATCH_SIZE = 5

POST_URL_RE = re.compile(r"/(p|reel|tv)/([^/?#]+)", re.IGNORECASE)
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


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_dotenv_dict(path: Path) -> dict[str, str]:
    """Read KEY=VALUE pairs from a .env file without mutating os.environ."""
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
    return loaded


def extract_profile_username(url: str) -> str | None:
    """Return the Instagram username for a profile, /reels/, or /<user>/p|reel/ URL."""
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlsplit(raw)
    if "instagram.com" not in parsed.netloc.lower():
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


def parse_post_url_tuple(raw: str) -> tuple[str, str, str] | None:
    """Parse an Instagram post/reel URL into (code, kind, canonical_url), or None."""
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
    return code, kind, f"https://www.instagram.com/{kind}/{code}/"


def default_list_path(url: str, lists_dir: Path = DEFAULT_LISTS_DIR) -> Path:
    """Return the default .json list path for a given Instagram URL."""
    username = extract_profile_username(url)
    stem = username or "selected_posts"
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", stem.lower()).strip("_") or "selected_posts"
    return lists_dir / f"{safe}.json"


def parse_port_text(raw: str) -> int | None:
    """Parse a valid TCP port (1-65535), returning None if invalid."""
    text = (raw or "").strip()
    if not text.isdigit():
        return None
    port = int(text)
    return port if 1 <= port <= 65535 else None


def parse_batch_size_text(raw: str) -> int | None:
    """Parse a positive integer batch size, returning None if invalid."""
    text = (raw or "").strip()
    if not text.isdigit():
        return None
    val = int(text)
    return val if val >= 1 else None


def load_list_json(path: Path) -> dict[str, Any]:
    """Read a JSON (or legacy .txt) list file into a normalized list document."""
    doc: dict[str, Any] = {
        "version": 1,
        "target_url": "",
        "updated_at": "",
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
    if not path.is_file():
        return doc
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return doc
    if not raw_text:
        return doc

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
        raw_items = raw_text.splitlines()

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if isinstance(raw, str):
            parsed = parse_post_url_tuple(raw)
            if not parsed or parsed[0] in seen:
                continue
            seen.add(parsed[0])
            items.append(
                {
                    "code": parsed[0],
                    "kind": parsed[1],
                    "url": parsed[2],
                    "status": "pending",
                    "added_at": _now_iso(),
                }
            )
        elif isinstance(raw, dict):
            parsed = parse_post_url_tuple(str(raw.get("url", "")))
            code = str(raw.get("code", "")).strip() or (parsed[0] if parsed else "")
            kind = str(raw.get("kind", "")).strip().lower() or (
                parsed[1] if parsed else "p"
            )
            if not code or code in seen:
                continue
            seen.add(code)
            if kind not in ("p", "reel", "tv"):
                kind = "p"
            status = str(raw.get("status", "pending")).strip().lower()
            if status not in ("pending", "completed", "warning", "error"):
                status = "pending"
            entry: dict[str, Any] = {
                "code": code,
                "kind": kind,
                "url": f"https://www.instagram.com/{kind}/{code}/",
                "status": status,
                "added_at": str(raw.get("added_at") or _now_iso()),
            }
            for extra in ("downloaded_at", "saved", "expected", "detail"):
                if extra in raw and raw[extra] is not None:
                    entry[extra] = raw[extra]
            items.append(entry)
    doc["items"] = items
    return doc


def save_list_json(path: Path, doc: dict[str, Any]) -> None:
    """Atomically save a JSON list file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc["version"] = 1
    doc["updated_at"] = _now_iso()
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    os.replace(tmp_path, path)


def merge_manual_urls_into_json(
    path: Path, raw_text: str, *, target_url: str = ""
) -> tuple[int, int, list[str], dict[str, Any]]:
    """Parse newline-separated URLs and merge them into a JSON list file.

    Returns (added_count, duplicate_count, invalid_lines, updated_doc).
    """
    doc = load_list_json(path)
    if target_url and not doc.get("target_url"):
        doc["target_url"] = target_url
    items: list[dict[str, Any]] = list(doc.get("items", []))
    seen = {it["code"] for it in items}

    added = 0
    duplicates = 0
    invalid: list[str] = []

    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = parse_post_url_tuple(line)
        if parsed is None:
            invalid.append(line)
            continue
        code, kind, canonical_url = parsed
        if code in seen:
            duplicates += 1
            continue
        seen.add(code)
        items.append(
            {
                "code": code,
                "kind": kind,
                "url": canonical_url,
                "status": "pending",
                "added_at": _now_iso(),
            }
        )
        added += 1

    doc["items"] = items
    if added > 0 or not path.is_file():
        save_list_json(path, doc)
    return added, duplicates, invalid, doc


def infer_username_from_pasted_urls(raw_text: str) -> str | None:
    """Return the first Instagram username found in newline-separated post/reel URLs."""
    for line in (raw_text or "").splitlines():
        user = extract_profile_username(line)
        if user:
            return user
    return None


def is_at_scroll_end(widget: Any, *, tolerance: float = 2.0) -> bool:
    """Return True when a scrollable widget is at (or within tolerance of) the bottom."""
    max_y = float(getattr(widget, "max_scroll_y", 0))
    if max_y <= 0:
        return True
    if bool(getattr(widget, "is_vertical_scroll_end", False)):
        return True
    scroll_y = float(getattr(widget, "scroll_y", 0))
    return scroll_y >= max_y - tolerance


def copy_text_to_system_clipboard(text: str) -> bool:
    """Best-effort copy to a Linux system clipboard utility if installed."""
    candidates: tuple[list[str], ...] = (
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    )
    for cmd in candidates:
        if not shutil.which(cmd[0]):
            continue
        try:
            proc = subprocess.run(
                cmd,
                input=text,
                text=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False


def write_control_action(control_file: Path, action: str) -> None:
    """Atomically write a control command for ig_select_auto.py."""
    control_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = control_file.with_suffix(control_file.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps({"action": action, "ts": _now_iso()}) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, control_file)


def build_worker_command(
    *,
    mode: str,
    url: str,
    list_file: Path,
    cdp_port: int,
    batch_size: int,
    env_file: Path,
    verbose: bool,
    dry_run: bool,
    fresh: bool = False,
    reload_extension: bool = False,
    control_file: Path = DEFAULT_CONTROL_FILE,
) -> list[str]:
    """Build the `uv run` command for ig_select_auto.py."""
    cmd = [
        "uv",
        "run",
        str(WORKER_SCRIPT),
        "--mode",
        mode,
        "--list-file",
        str(list_file),
        "--cdp-port",
        str(cdp_port),
        "--batch-size",
        str(batch_size),
        "--env-file",
        str(env_file),
        "--control-file",
        str(control_file),
    ]
    if url.strip():
        cmd.extend(["--url", url.strip()])
    if reload_extension:
        cmd.append("--reload-chrome-extension")
    if verbose:
        cmd.append("--verbose")
    if dry_run:
        cmd.append("--dry-run")
    if fresh:
        cmd.append("--fresh")
    return cmd


class IgSelectApp(App[int]):
    """Standalone Textual TUI for selecting and batch-downloading Instagram posts/reels."""

    TITLE = "Instagram Post Selector & Downloader"
    CSS = """
    #setup-view {
        padding: 1 2;
        height: 1fr;
    }
    #env-info {
        color: $text-muted;
        margin-bottom: 1;
    }
    .section-title {
        text-style: bold;
        margin-top: 1;
    }
    #inline-settings {
        height: auto;
        margin-top: 1;
    }
    .small-field {
        width: 1fr;
        margin-right: 2;
        height: auto;
    }
    #manual-add-box {
        height: auto;
        margin-top: 1;
        padding: 0 1 1 1;
        border: round $secondary;
    }
    #manual-add-input {
        height: 4;
        margin-top: 1;
    }
    #manual-add-actions {
        height: auto;
        margin-top: 1;
    }
    #manual-add-actions Button {
        margin-right: 2;
    }
    #manual-add-feedback {
        margin-top: 1;
        color: $success;
    }
    #manual-add-feedback.error {
        color: $error;
    }
    #status-banner {
        margin: 1 0;
        padding: 0 1;
        border: round $primary;
    }
    #status-banner.error {
        border: round $error;
        color: $error;
    }
    #checkpoint-info {
        margin: 0 0 1 0;
        padding: 0 1;
        border: round $warning;
        color: $warning;
    }
    #mode-row {
        height: auto;
        margin-bottom: 1;
    }
    #mode-set {
        width: 1fr;
        height: auto;
    }
    #button-row {
        height: auto;
        margin-top: 1;
    }
    #button-row Button {
        margin-right: 2;
    }
    #run-view {
        height: 1fr;
        padding: 0 1;
    }
    #run-status {
        height: auto;
        padding: 0 1;
        background: $boost;
        margin-bottom: 1;
    }
    #run-controls {
        height: auto;
        margin-bottom: 1;
    }
    #run-controls Button {
        margin-right: 2;
    }
    #panes {
        height: 1fr;
    }
    .pane-box {
        border: round $primary;
        height: 1fr;
        width: 1fr;
    }
    .pane-header {
        height: auto;
        padding: 0 1;
        margin-bottom: 1;
        align: right middle;
    }
    .copy-btn {
        min-width: 18;
        height: 1;
        border: none;
    }
    #log-pane {
        margin-right: 1;
    }
    #log-stream {
        height: 1fr;
        padding: 0 1;
    }
    #summary-scroll {
        height: 1fr;
        padding: 0 1;
    }
    .hidden {
        display: none;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        ("d", "start_download_now", "Start Download"),
        ("p", "pause_run", "Pause"),
        ("s", "stop_run", "Stop"),
        ("r", "new_run", "New Run"),
        ("q", "quit_app", "Quit"),
    ]

    def __init__(
        self,
        *,
        initial_url: str = "",
        reload_extension: bool = False,
        initial_list_file: Path | None = None,
        initial_port: int | None = None,
        env_file: Path = DEFAULT_ENV_FILE,
        lists_dir: Path = DEFAULT_LISTS_DIR,
        control_file: Path = DEFAULT_CONTROL_FILE,
    ) -> None:
        super().__init__()
        self.reload_extension = reload_extension
        self.env_file = env_file
        self.lists_dir = lists_dir
        self.control_file = control_file
        self.env_values = load_dotenv_dict(env_file)
        self.initial_url = (
            initial_url.strip()
            or os.environ.get("IG_URL", "").strip()
            or self.env_values.get("IG_URL", "").strip()
            or os.environ.get("URL", "").strip()
            or self.env_values.get("URL", "").strip()
        )
        env_port_raw = (
            os.environ.get("IG_CDP_PORT", "").strip()
            or self.env_values.get("IG_CDP_PORT", "").strip()
            or os.environ.get("CDP_PORT", "").strip()
            or self.env_values.get("CDP_PORT", "").strip()
        )
        resolved_port = (
            initial_port
            if initial_port is not None
            else parse_port_text(env_port_raw) or DEFAULT_CDP_PORT
        )
        self.initial_port = str(resolved_port)
        self.custom_list_edited = initial_list_file is not None
        self.initial_list_path = (
            str(initial_list_file)
            if initial_list_file is not None
            else str(default_list_path(self.initial_url, lists_dir=lists_dir))
        )
        self._last_auto_list_path = self.initial_list_path

        self.proc: asyncio.subprocess.Process | None = None
        self.proc_pgid: int | None = None
        self.active_mode: str = ""
        self.active_phase: str = ""  # selecting | running | finished
        self.active_verbose: bool = False
        self.active_list_file: Path | None = None
        self.start_download_requested: bool = False
        self.pause_requested: bool = False
        self.stopping: bool = False
        self.run_started_at: float = 0.0
        self.log_offset: int = 0
        self.log_text_chunks: list[str] = []
        self.last_summary_text: str = ""
        self.exit_code: int = 0
        self._pre_run_log_mtime: float = 0.0
        self._pre_run_summary_mtime: float = 0.0

    def compose(self) -> ComposeResult:
        webhook_set = bool(
            os.environ.get("IG_DISCORD_WEBHOOK_URL", "").strip()
            or self.env_values.get("IG_DISCORD_WEBHOOK_URL", "").strip()
            or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
            or self.env_values.get("DISCORD_WEBHOOK_URL", "").strip()
        )
        profile_val = (
            os.environ.get("IG_CHROME_PROFILE_DIR", "").strip()
            or self.env_values.get("IG_CHROME_PROFILE_DIR", "").strip()
            or os.environ.get("CHROME_PROFILE_DIR", "").strip()
            or self.env_values.get("CHROME_PROFILE_DIR", "").strip()
            or str(DEFAULT_PROFILE_DIR)
        )
        env_summary = (
            f".env: {self.env_file.name} ({'loaded' if self.env_file.is_file() else 'not found'})  |  "
            f"Discord webhook: {'configured' if webhook_set else 'disabled'}  |  "
            f"Chrome profile: {profile_val}"
        )

        yield Header()

        with VerticalScroll(id="setup-view"):
            yield Static(env_summary, id="env-info")
            yield Label(
                "Instagram Profile URL (for Step 1 visual selection in Chrome)",
                classes="section-title",
            )
            yield Input(
                value=self.initial_url,
                placeholder="https://www.instagram.com/<username>/",
                id="url-input",
            )

            yield Label(
                "JSON List file (stored under chrome_extension_media_downloader/lists/)",
                classes="section-title",
            )
            yield Input(
                value=self.initial_list_path,
                placeholder=str(self.lists_dir / "selected_posts.json"),
                id="list-input",
            )

            with Vertical(id="manual-add-box"):
                yield Label(
                    "Manual Add — paste post/reel URLs (one per line) to auto-merge into JSON",
                    classes="section-title",
                )
                yield TextArea("", id="manual-add-input")
                with Horizontal(id="manual-add-actions"):
                    yield Button(
                        "Add Pasted URLs to JSON List",
                        variant="primary",
                        id="manual-add-btn",
                    )
                    yield Button(
                        "Clear Paste Box",
                        variant="default",
                        id="manual-clear-btn",
                    )
                yield Static("", id="manual-add-feedback", classes="hidden")

            with Horizontal(id="inline-settings"):
                with Vertical(classes="small-field"):
                    yield Label("Chrome CDP Port (editable)", classes="section-title")
                    yield Input(
                        value=self.initial_port,
                        placeholder=str(DEFAULT_CDP_PORT),
                        id="port-input",
                    )
                with Vertical(classes="small-field"):
                    yield Label(
                        "Batch Size (posts before 5-10m delay)", classes="section-title"
                    )
                    yield Input(
                        value=str(DEFAULT_BATCH_SIZE),
                        placeholder=str(DEFAULT_BATCH_SIZE),
                        id="batch-input",
                    )

            yield Static("", id="status-banner")
            yield Static("", id="checkpoint-info", classes="hidden")
            yield Checkbox(
                "Start fresh (reset completed status and re-download all items in list)",
                id="fresh-cb",
                classes="hidden",
            )

            yield Label("Output mode", classes="section-title")
            with Horizontal(id="mode-row"):
                with RadioSet(id="mode-set"):
                    yield RadioButton(
                        "Verbose — vertical split: live .log (left) + live _summary.txt (right)",
                        id="mode-verbose",
                        value=True,
                    )
                    yield RadioButton(
                        "Silent — full-width live _summary.txt only",
                        id="mode-silent",
                    )

            yield Checkbox(
                "Dry run (preview downloads and delays without clicking or posting to Discord)",
                id="dry-run-cb",
            )

            with Horizontal(id="button-row"):
                yield Button(
                    "Open Chrome & Select",
                    variant="primary",
                    id="select-btn",
                )
                yield Button(
                    "Download List Now",
                    variant="success",
                    id="download-btn",
                )
                yield Button("Quit", variant="default", id="quit-btn")

        with Vertical(id="run-view", classes="hidden"):
            yield Static("Ready.", id="run-status")
            with Horizontal(id="run-controls"):
                yield Button(
                    "Start Download (d)",
                    variant="success",
                    id="start-dl-btn",
                    classes="hidden",
                )
                yield Button(
                    "Pause after batch (p)",
                    variant="warning",
                    id="pause-btn",
                    classes="hidden",
                )
                yield Button("Stop (s)", variant="error", id="stop-btn")
                yield Button(
                    "New Run (r)", variant="primary", id="new-run-btn", disabled=True
                )
                yield Button("Quit (q)", variant="default", id="run-quit-btn")
            with Horizontal(id="panes"):
                with Vertical(id="log-pane", classes="pane-box"):
                    with Horizontal(classes="pane-header"):
                        yield Button(
                            "Copy Log to Clipboard",
                            id="copy-log-btn",
                            classes="copy-btn",
                        )
                    yield RichLog(
                        id="log-stream",
                        highlight=False,
                        markup=False,
                        wrap=True,
                        auto_scroll=False,
                    )
                with Vertical(id="summary-pane", classes="pane-box"):
                    with Horizontal(classes="pane-header"):
                        yield Button(
                            "Copy Summary to Clipboard",
                            id="copy-summary-btn",
                            classes="copy-btn",
                        )
                    with VerticalScroll(id="summary-scroll"):
                        yield Static("Waiting for summary...", id="summary-content")

        yield Footer()

    def on_mount(self) -> None:
        self._refresh_setup_state()
        self.query_one("#url-input", Input).focus()
        self.set_interval(0.5, self._poll_run)

    def _current_list_path(self) -> Path | None:
        raw = self.query_one("#list-input", Input).value.strip()
        return Path(raw).expanduser() if raw else None

    def _refresh_setup_state(self) -> None:
        port = parse_port_text(self.query_one("#port-input", Input).value)
        batch_size = parse_batch_size_text(self.query_one("#batch-input", Input).value)
        list_path = self._current_list_path()
        url_val = self.query_one("#url-input", Input).value.strip()

        banner = self.query_one("#status-banner", Static)
        select_btn = self.query_one("#select-btn", Button)
        download_btn = self.query_one("#download-btn", Button)

        errors: list[str] = []
        if port is None:
            errors.append("CDP port must be an integer between 1 and 65535.")
        if batch_size is None:
            errors.append("Batch size must be an integer >= 1.")
        if list_path is None:
            errors.append("List file path is required.")
        if (
            url_val
            and "instagram.com" not in urllib.parse.urlsplit(url_val).netloc.lower()
        ):
            errors.append(
                "URL should be an instagram.com URL (or leave blank to open Instagram Home)."
            )

        if errors:
            banner.update(" ".join(errors))
            banner.add_class("error")
            select_btn.disabled = True
            download_btn.disabled = True
            self._refresh_progress_banner(None)
            return

        assert list_path is not None
        doc = load_list_json(list_path)
        items = doc.get("items", [])
        pending_n = sum(
            1 for it in items if it.get("status") not in ("completed", "warning")
        )
        done_n = len(items) - pending_n
        user_label = extract_profile_username(url_val)
        target_note = f"@{user_label}" if user_label else (url_val or "Instagram Home")
        banner.remove_class("error")
        banner.update(
            f"Ready — Target: {target_note}  |  Port: {port}  |  Batch: {batch_size}  |  "
            f"List: {len(items)} URL(s) ({pending_n} pending, {done_n} downloaded)"
        )
        select_btn.disabled = False
        download_btn.disabled = len(items) == 0
        self._refresh_progress_banner(doc if items else None)

    def _refresh_progress_banner(self, doc: dict[str, Any] | None) -> None:
        banner = self.query_one("#checkpoint-info", Static)
        fresh_cb = self.query_one("#fresh-cb", Checkbox)
        if doc is None:
            banner.update("")
            banner.add_class("hidden")
            fresh_cb.value = False
            fresh_cb.add_class("hidden")
            return
        items = doc.get("items", [])
        done_n = sum(1 for it in items if it.get("status") in ("completed", "warning"))
        failed_n = sum(1 for it in items if it.get("status") == "error")
        pending_n = len(items) - done_n
        if done_n == 0 and failed_n == 0:
            banner.update("")
            banner.add_class("hidden")
            fresh_cb.value = False
            fresh_cb.add_class("hidden")
            return
        status = doc.get("status", "paused")
        updated = doc.get("updated_at", "")
        when_note = f" on {updated}" if updated else ""
        retry_note = f", {failed_n} failed to retry" if failed_n else ""
        banner.update(
            f"List progress ({status}{when_note}): {done_n} already downloaded"
            f"{retry_note}, {pending_n} pending — already-downloaded posts will be skipped."
        )
        banner.remove_class("hidden")
        fresh_cb.remove_class("hidden")

    def _handle_manual_add(self) -> None:
        textarea = self.query_one("#manual-add-input", TextArea)
        feedback = self.query_one("#manual-add-feedback", Static)
        raw_text = textarea.text
        if not raw_text.strip():
            feedback.update("Paste one or more Instagram post/reel URLs first.")
            feedback.add_class("error")
            feedback.remove_class("hidden")
            return

        # If profile URL was blank and list path wasn't manually customized, infer <user>.json.
        url_input = self.query_one("#url-input", Input)
        if not self.custom_list_edited and not url_input.value.strip():
            inferred_user = infer_username_from_pasted_urls(raw_text)
            if inferred_user:
                inferred_path = str(
                    default_list_path(
                        f"https://www.instagram.com/{inferred_user}/",
                        lists_dir=self.lists_dir,
                    )
                )
                self._last_auto_list_path = inferred_path
                self.query_one("#list-input", Input).value = inferred_path

        list_path = self._current_list_path()
        if list_path is None:
            feedback.update("Enter a valid list file path above first.")
            feedback.add_class("error")
            feedback.remove_class("hidden")
            return

        added, duplicates, invalid, doc = merge_manual_urls_into_json(
            list_path, raw_text, target_url=url_input.value.strip()
        )
        total = len(doc.get("items", []))
        parts = [f"Added {added} new URL(s) to {list_path.name} (total: {total})"]
        if duplicates:
            parts.append(f"{duplicates} duplicate(s) skipped")
        if invalid:
            parts.append(f"{len(invalid)} unrecognized line(s) ignored")
        msg = " — ".join(parts) + "."
        feedback.update(msg)
        feedback.set_class(added == 0 and bool(invalid), "error")
        feedback.remove_class("hidden")

        if added > 0:
            textarea.text = "\n".join(invalid)
        self._refresh_setup_state()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "url-input":
            if not self.custom_list_edited:
                new_path = str(default_list_path(event.value, lists_dir=self.lists_dir))
                self._last_auto_list_path = new_path
                self.query_one("#list-input", Input).value = new_path
            self._refresh_setup_state()
        elif event.input.id == "list-input":
            if event.value != self._last_auto_list_path:
                self.custom_list_edited = True
            self._refresh_setup_state()
        elif event.input.id in ("port-input", "batch-input"):
            self._refresh_setup_state()

    def _copy_pane_text(self, label: str, text: str) -> None:
        if not text.strip():
            self.notify(
                f"No {label} content to copy yet.", severity="warning", timeout=3
            )
            return
        self.copy_to_clipboard(text)
        copy_text_to_system_clipboard(text)
        line_count = len(text.splitlines())
        self.notify(f"Copied {label} to clipboard ({line_count} lines).", timeout=3)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        btn_id = event.button.id
        if btn_id == "manual-add-btn":
            self._handle_manual_add()
        elif btn_id == "manual-clear-btn":
            self.query_one("#manual-add-input", TextArea).text = ""
            feedback = self.query_one("#manual-add-feedback", Static)
            feedback.update("")
            feedback.add_class("hidden")
        elif btn_id == "select-btn":
            await self._start_worker(mode="select-and-download")
        elif btn_id == "download-btn":
            await self._start_worker(mode="download")
        elif btn_id == "start-dl-btn":
            await self.action_start_download_now()
        elif btn_id == "pause-btn":
            await self.action_pause_run()
        elif btn_id == "stop-btn":
            await self.action_stop_run()
        elif btn_id == "new-run-btn":
            self.action_new_run()
        elif btn_id == "copy-log-btn":
            self._copy_pane_text("log", "".join(self.log_text_chunks))
        elif btn_id == "copy-summary-btn":
            self._copy_pane_text("summary", self.last_summary_text)
        elif btn_id in ("quit-btn", "run-quit-btn"):
            await self.action_quit_app()

    async def _start_worker(self, *, mode: str) -> None:
        if self.proc is not None and self.proc.returncode is None:
            return
        port = parse_port_text(self.query_one("#port-input", Input).value)
        batch_size = parse_batch_size_text(self.query_one("#batch-input", Input).value)
        list_path = self._current_list_path()
        if port is None or batch_size is None or list_path is None:
            self._refresh_setup_state()
            return

        url = self.query_one("#url-input", Input).value.strip()
        mode_set = self.query_one("#mode-set", RadioSet)
        verbose = (
            mode_set.pressed_button is not None
            and mode_set.pressed_button.id == "mode-verbose"
        )
        dry_run = self.query_one("#dry-run-cb", Checkbox).value
        fresh_cb = self.query_one("#fresh-cb", Checkbox)
        fresh = (not fresh_cb.has_class("hidden")) and fresh_cb.value

        self.active_mode = mode
        self.active_phase = "selecting" if mode == "select-and-download" else "running"
        self.active_verbose = verbose
        self.active_list_file = list_path
        self.start_download_requested = False
        self.pause_requested = False
        self.stopping = False
        try:
            self.control_file.unlink(missing_ok=True)
        except OSError:
            pass
        self.run_started_at = time.monotonic()
        self.log_offset = 0
        self.log_text_chunks = []
        self.last_summary_text = ""

        self.query_one("#setup-view").add_class("hidden")
        self.query_one("#run-view").remove_class("hidden")

        log_pane = self.query_one("#log-pane", Vertical)
        summary_pane = self.query_one("#summary-pane", Vertical)
        log_pane.border_title = f"Live Log — {LOG_FILE.name}"
        summary_pane.border_title = f"Live Summary & Queue — {SUMMARY_FILE.name}"
        log_pane.set_class(not verbose, "hidden")

        self.query_one("#log-stream", RichLog).clear()
        self.query_one("#summary-scroll", VerticalScroll).scroll_home(animate=False)
        self.query_one("#summary-content", Static).update(
            f"Launching Chrome on port {port}..."
        )

        self._sync_run_buttons()
        self.query_one("#stop-btn", Button).disabled = False
        self.query_one("#new-run-btn", Button).disabled = True

        cmd = build_worker_command(
            mode=mode,
            url=url,
            list_file=list_path,
            cdp_port=port,
            batch_size=batch_size,
            env_file=self.env_file,
            verbose=verbose,
            dry_run=dry_run,
            fresh=fresh,
            reload_extension=self.reload_extension,
            control_file=self.control_file,
        )
        self._pre_run_log_mtime = (
            LOG_FILE.stat().st_mtime if LOG_FILE.is_file() else 0.0
        )
        self._pre_run_summary_mtime = (
            SUMMARY_FILE.stat().st_mtime if SUMMARY_FILE.is_file() else 0.0
        )

        self.query_one("#run-status", Static).update(
            f"Starting ig_select_auto.py ({mode}, port {port}, list {list_path.name})..."
        )
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        self.proc_pgid = self.proc.pid

    def _sync_run_buttons(self) -> None:
        start_dl_btn = self.query_one("#start-dl-btn", Button)
        pause_btn = self.query_one("#pause-btn", Button)

        is_selecting = self.active_phase == "selecting"
        is_downloading = self.active_phase == "running"

        start_dl_btn.set_class(not is_selecting, "hidden")
        start_dl_btn.disabled = (not is_selecting) or self.start_download_requested

        can_pause = is_downloading
        pause_btn.set_class(not can_pause, "hidden")
        pause_btn.disabled = (not can_pause) or self.pause_requested

    @staticmethod
    def _pgid_alive(pgid: int) -> bool:
        proc_root = Path("/proc")
        if proc_root.is_dir():
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                rparen = stat.rfind(")")
                if rparen == -1:
                    continue
                fields = stat[rparen + 2 :].split()
                if len(fields) >= 3 and fields[2] == str(pgid) and fields[0] != "Z":
                    return True
            return False
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    @staticmethod
    def _signal_pgid(pgid: int, sig: signal.Signals) -> bool:
        try:
            os.killpg(pgid, sig)
            return True
        except ProcessLookupError:
            return False

    async def _terminate_child_group(self, *, graceful_timeout: float = 4.0) -> None:
        proc = self.proc
        pgid = self.proc_pgid or (proc.pid if proc is not None else None)
        if pgid is None:
            return

        async def _wait_pgid_gone(timeout_s: float) -> bool:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if proc is not None and proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=0.15)
                    except TimeoutError:
                        pass
                if not self._pgid_alive(pgid):
                    return True
                await asyncio.sleep(0.1)
            return not self._pgid_alive(pgid)

        self._signal_pgid(pgid, signal.SIGINT)
        if not await _wait_pgid_gone(graceful_timeout):
            self._signal_pgid(pgid, signal.SIGTERM)
            if not await _wait_pgid_gone(2.0):
                self._signal_pgid(pgid, signal.SIGKILL)
                await _wait_pgid_gone(1.0)
        if proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except TimeoutError:
                pass
        self.proc_pgid = None

    def _render_summary_with_queue(self, summary_text: str) -> str:
        if self.active_phase != "selecting" or self.active_list_file is None:
            return summary_text
        doc = load_list_json(self.active_list_file)
        items = doc.get("items", [])
        pending = [
            it for it in items if it.get("status") not in ("completed", "warning")
        ]
        done = [it for it in items if it.get("status") in ("completed", "warning")]
        queue_lines = [
            "",
            f"Live Queue ({len(pending)} pending, {len(done)} done in {self.active_list_file.name}):",
        ]
        if not pending:
            queue_lines.append("  (Click + on any post/reel tile in Chrome to add it)")
        else:
            for idx, it in enumerate(pending, start=1):
                queue_lines.append(f"  {idx}. {it['url']}")
        return summary_text.rstrip() + "\n" + "\n".join(queue_lines) + "\n"

    def _poll_run(self) -> None:
        if not self.active_mode:
            return

        if self.active_verbose and LOG_FILE.is_file():
            try:
                st = LOG_FILE.stat()
                if st.st_mtime >= self._pre_run_log_mtime:
                    if st.st_size < self.log_offset:
                        self.log_offset = 0
                        self.log_text_chunks = []
                    if st.st_size > self.log_offset:
                        with LOG_FILE.open(
                            "r", encoding="utf-8", errors="replace"
                        ) as fh:
                            fh.seek(self.log_offset)
                            chunk = fh.read()
                            self.log_offset = fh.tell()
                        if chunk:
                            self.log_text_chunks.append(chunk)
                            log_stream = self.query_one("#log-stream", RichLog)
                            should_scroll = is_at_scroll_end(log_stream)
                            for line in chunk.splitlines():
                                log_stream.write(line, scroll_end=False)
                            if should_scroll:
                                log_stream.scroll_end(animate=False)
                                self.call_after_refresh(
                                    log_stream.scroll_end, animate=False
                                )
            except OSError:
                pass

        if SUMMARY_FILE.is_file():
            try:
                st = SUMMARY_FILE.stat()
                if st.st_mtime >= self._pre_run_summary_mtime:
                    raw_summary = SUMMARY_FILE.read_text(
                        encoding="utf-8", errors="replace"
                    )
                    first_line = raw_summary.splitlines()[0] if raw_summary else ""
                    if first_line.startswith("Status: selecting"):
                        if not self.start_download_requested:
                            self.active_phase = "selecting"
                    elif first_line.startswith("Status: running"):
                        self.start_download_requested = False
                        self.active_phase = "running"
                    self._sync_run_buttons()

                    display_text = self._render_summary_with_queue(raw_summary)
                    if display_text != self.last_summary_text:
                        summary_scroll = self.query_one(
                            "#summary-scroll", VerticalScroll
                        )
                        should_scroll = is_at_scroll_end(summary_scroll)
                        self.last_summary_text = display_text
                        self.query_one("#summary-content", Static).update(display_text)
                        if should_scroll:
                            self.call_after_refresh(
                                summary_scroll.scroll_end, animate=False
                            )
            except OSError:
                pass

        if self.proc is not None:
            rc = self.proc.returncode
            elapsed = int(time.monotonic() - self.run_started_at)
            if rc is not None:
                if self.proc_pgid is not None and self._pgid_alive(self.proc_pgid):
                    self._signal_pgid(self.proc_pgid, signal.SIGTERM)
                self.exit_code = rc
                self.active_phase = "finished"
                self._sync_run_buttons()
                if self.stopping:
                    verb = "Stopped"
                elif self.pause_requested and rc == 0:
                    verb = "Paused"
                else:
                    verb = "Finished"
                self.query_one("#run-status", Static).update(
                    f"{verb} ig_select_auto.py — exit code {rc} ({elapsed}s)"
                )
                self.query_one("#stop-btn", Button).disabled = True
                self.query_one("#new-run-btn", Button).disabled = False
                self.proc = None
                self.proc_pgid = None
                self.stopping = False
            elif not self.stopping:
                if self.active_phase == "selecting":
                    items = (
                        load_list_json(self.active_list_file).get("items", [])
                        if self.active_list_file is not None
                        else []
                    )
                    pending_n = sum(
                        1
                        for it in items
                        if it.get("status") not in ("completed", "warning")
                    )
                    self.query_one("#run-status", Static).update(
                        f"Selecting in Chrome — {pending_n} pending ({elapsed}s). "
                        "Click + on tiles in Chrome, then press 'd' or click Start Download."
                    )
                else:
                    pause_suffix = (
                        " — pausing after current batch..."
                        if self.pause_requested
                        else ""
                    )
                    self.query_one("#run-status", Static).update(
                        f"Downloading selected posts — {elapsed}s elapsed{pause_suffix}"
                    )

    async def action_start_download_now(self) -> None:
        if (
            self.proc is None
            or self.proc.returncode is not None
            or self.active_phase != "selecting"
            or self.start_download_requested
            or self.stopping
        ):
            return
        try:
            write_control_action(self.control_file, "start_download")
        except OSError:
            return
        self.start_download_requested = True
        self.active_phase = "running"
        self._sync_run_buttons()
        self.query_one("#run-status", Static).update(
            "Starting batched download in the same Chrome window..."
        )

    async def action_pause_run(self) -> None:
        if (
            self.proc is None
            or self.proc.returncode is not None
            or self.active_phase != "running"
            or self.pause_requested
            or self.stopping
        ):
            return
        try:
            write_control_action(self.control_file, "pause")
        except OSError:
            return
        self.pause_requested = True
        self._sync_run_buttons()
        self.query_one("#run-status", Static).update(
            "Pause requested — finishing current batch and saving progress..."
        )

    async def action_stop_run(self) -> None:
        if self.proc is None or self.stopping:
            return
        self.stopping = True
        self.query_one("#start-dl-btn", Button).disabled = True
        self.query_one("#pause-btn", Button).disabled = True
        self.query_one("#stop-btn", Button).disabled = True
        self.query_one("#run-status", Static).update(
            "Stopping script and closing launched Chrome..."
        )
        await self._terminate_child_group(graceful_timeout=4.0)
        self._poll_run()

    def action_new_run(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            return
        self.active_mode = ""
        self.active_phase = ""
        self.start_download_requested = False
        self.pause_requested = False
        self.stopping = False
        self.query_one("#run-view").add_class("hidden")
        self.query_one("#setup-view").remove_class("hidden")
        self._refresh_setup_state()

    async def action_quit_app(self) -> None:
        if self.proc is not None or self.proc_pgid is not None:
            await self._terminate_child_group(graceful_timeout=3.0)
        self.exit(self.exit_code)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Standalone Textual TUI for selecting & batch-downloading Instagram posts/reels."
    )
    parser.add_argument(
        "--url",
        default="",
        help="Optional initial Instagram profile URL to pre-fill.",
    )
    parser.add_argument(
        "--list-file",
        type=Path,
        default=None,
        help="Optional JSON list file path to pre-fill.",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=None,
        help=f"Optional initial Chrome CDP port (default: IG_CDP_PORT env or {DEFAULT_CDP_PORT}).",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"Path to .env file (default: {DEFAULT_ENV_FILE}).",
    )
    add_reload_argument(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    app = IgSelectApp(
        reload_extension=args.reload_chrome_extension,
        initial_url=args.url,
        initial_list_file=args.list_file,
        initial_port=args.cdp_port,
        env_file=args.env_file,
    )
    result = app.run()
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    sys.exit(main())
