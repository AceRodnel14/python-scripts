#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "textual>=1,<2",
# ]
# ///
"""Interactive Textual TUI launcher for Instagram Media Downloader automation scripts.

Prompts for a target Instagram URL (pre-filled from .env or --url), detects which
ig_*_auto.py script applies (asking for confirmation/choice when a profile URL can
be used for Posts, Reels, Highlights, or Stories), asks for Verbose vs Silent mode,
and runs the chosen script via `uv run`:

  - Verbose mode: 50/50 vertical split showing live <script>.log (left) and live
    <script>_summary.txt (right), with --verbose passed to the child script.
  - Silent mode: full-width live view of <script>_summary.txt.

Usage:
    uv run chrome_extension_media_downloader/ig_auto.py
    uv run chrome_extension_media_downloader/ig_auto.py --url https://www.instagram.com/<user>/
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
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from textual.app import App, ComposeResult
from textual.binding import BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    Footer,
    Header,
    Input,
    Label,
    RadioButton,
    RadioSet,
    RichLog,
    Select,
    Static,
)

if __package__:
    from . import profile_scan
    from .extension_settings import add_reload_argument
    from .login_check import launch_browser, launch_login_check
else:
    import profile_scan
    from extension_settings import add_reload_argument
    from login_check import launch_browser, launch_login_check

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = SCRIPT_DIR / ".env"
DEFAULT_STATE_DIR = SCRIPT_DIR / ".state"
DEFAULT_PROFILE_DIR = Path.home() / ".mediadownloader-chrome-profile"
DEFAULT_URL = "https://instagram.com"
PAUSABLE_ACTIONS = frozenset({"posts", "reels"})

LOGIN_RE = re.compile(r"/(accounts/login|challenge|login)\b", re.IGNORECASE)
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


@dataclass(frozen=True)
class ActionSpec:
    key: str
    label: str
    script_name: str
    log_name: str
    summary_name: str


ACTIONS: dict[str, ActionSpec] = {
    "posts": ActionSpec(
        key="posts",
        label="Posts (ig_posts_auto.py)",
        script_name="ig_posts_auto.py",
        log_name="ig_posts_auto.log",
        summary_name="ig_posts_auto_summary.txt",
    ),
    "reels": ActionSpec(
        key="reels",
        label="Reels (ig_reels_auto.py)",
        script_name="ig_reels_auto.py",
        log_name="ig_reels_auto.log",
        summary_name="ig_reels_auto_summary.txt",
    ),
    "highlights": ActionSpec(
        key="highlights",
        label="Highlights (ig_highlights_auto.py)",
        script_name="ig_highlights_auto.py",
        log_name="ig_highlights_auto.log",
        summary_name="ig_highlights_auto_summary.txt",
    ),
    "stories": ActionSpec(
        key="stories",
        label="Stories (ig_stories_auto.py)",
        script_name="ig_stories_auto.py",
        log_name="ig_stories_auto.log",
        summary_name="ig_stories_auto_summary.txt",
    ),
}


@dataclass(frozen=True)
class UrlDetection:
    kind: str  # home | stories | highlight | reels | saved | profile | invalid
    candidates: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class DownloadPacing:
    batch_size: int | None = None
    item_delay_min: int = 5
    item_delay_max: int = 30
    delay_min: int = 5
    delay_max: int = 10

    def __post_init__(self) -> None:
        if self.batch_size is not None and self.batch_size < 1:
            raise ValueError("Items per batch must be at least 1.")
        if not 0 <= self.item_delay_min <= self.item_delay_max:
            raise ValueError(
                "Download delay must satisfy 0 ≤ minimum ≤ maximum seconds."
            )
        if not 0 <= self.delay_min <= self.delay_max:
            raise ValueError("Batch delay must satisfy 0 ≤ minimum ≤ maximum minutes.")

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> DownloadPacing:
        return cls(
            batch_size=args.batch_size,
            item_delay_min=(
                DEFAULT_PACING.item_delay_min
                if args.item_delay_min is None
                else args.item_delay_min
            ),
            item_delay_max=(
                DEFAULT_PACING.item_delay_max
                if args.item_delay_max is None
                else args.item_delay_max
            ),
            delay_min=(
                DEFAULT_PACING.delay_min if args.delay_min is None else args.delay_min
            ),
            delay_max=(
                DEFAULT_PACING.delay_max if args.delay_max is None else args.delay_max
            ),
        )

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str],
        args: argparse.Namespace | None = None,
    ) -> DownloadPacing:
        overrides = (
            {
                "batch_size": args.batch_size,
                "item_delay_min": args.item_delay_min,
                "item_delay_max": args.item_delay_max,
                "delay_min": args.delay_min,
                "delay_max": args.delay_max,
            }
            if args is not None
            else None
        )
        resolved = profile_scan.resolve_pacing_values(
            "IG",
            env,
            defaults={
                "batch_size": DEFAULT_PACING.batch_size,
                "item_delay_min": DEFAULT_PACING.item_delay_min,
                "item_delay_max": DEFAULT_PACING.item_delay_max,
                "delay_min": DEFAULT_PACING.delay_min,
                "delay_max": DEFAULT_PACING.delay_max,
            },
            overrides=overrides,
        )
        return cls(
            batch_size=resolved["batch_size"],
            item_delay_min=int(resolved["item_delay_min"]),  # type: ignore[arg-type]
            item_delay_max=int(resolved["item_delay_max"]),  # type: ignore[arg-type]
            delay_min=int(resolved["delay_min"]),  # type: ignore[arg-type]
            delay_max=int(resolved["delay_max"]),  # type: ignore[arg-type]
        )

    def to_env_updates(self) -> dict[str, str]:
        return profile_scan.pacing_env_updates(
            "IG",
            batch_size=self.batch_size,
            item_delay_min=self.item_delay_min,
            item_delay_max=self.item_delay_max,
            delay_min=self.delay_min,
            delay_max=self.delay_max,
        )


DEFAULT_PACING = DownloadPacing()
PACING_INPUT_IDS = frozenset(
    {"batch-size", "item-delay-min", "item-delay-max", "delay-min", "delay-max"}
)


def add_pacing_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Optional items per batch for Posts/Reels (overrides IG_BATCH_SIZE in .env; default: one visual grid row).",
    )
    parser.add_argument(
        "--item-delay-min",
        type=int,
        default=None,
        help=(
            f"Minimum seconds between download attempts "
            f"(overrides IG_ITEM_DELAY_MIN in .env; default: {DEFAULT_PACING.item_delay_min})."
        ),
    )
    parser.add_argument(
        "--item-delay-max",
        type=int,
        default=None,
        help=(
            f"Maximum seconds between download attempts "
            f"(overrides IG_ITEM_DELAY_MAX in .env; default: {DEFAULT_PACING.item_delay_max})."
        ),
    )
    parser.add_argument(
        "--delay-min",
        type=int,
        default=None,
        help=(
            f"Minimum minutes between rows/batches "
            f"(overrides IG_DELAY_MIN in .env; default: {DEFAULT_PACING.delay_min})."
        ),
    )
    parser.add_argument(
        "--delay-max",
        type=int,
        default=None,
        help=(
            f"Maximum minutes between rows/batches "
            f"(overrides IG_DELAY_MAX in .env; default: {DEFAULT_PACING.delay_max})."
        ),
    )


def resolve_effective_url(url: str) -> str:
    """Return the trimmed URL or DEFAULT_URL when the input is blank."""
    raw = (url or "").strip()
    return raw if raw else DEFAULT_URL


def is_at_scroll_end(widget: Any, *, tolerance: float = 2.0) -> bool:
    """Return True when a scrollable widget is at (or within tolerance of) the bottom."""
    max_y = float(getattr(widget, "max_scroll_y", 0))
    if max_y <= 0:
        return True
    if bool(getattr(widget, "is_vertical_scroll_end", False)):
        return True
    scroll_y = float(getattr(widget, "scroll_y", 0))
    return scroll_y >= max_y - tolerance


class StickyScroll:
    """Track sticky-bottom following for a Textual scrollable widget.

    Keeps the pane pinned to the bottom across rapid polls, wrapped lines, and
    multi-pass Static relayouts while respecting manual scroll-up and resuming
    when scrolled back to the bottom.
    """

    def __init__(self, *, tolerance: float = 2.0) -> None:
        self.tolerance = tolerance
        self._pending_token = 0

    def reset(self) -> None:
        self._pending_token = 0

    def should_follow(self, widget: Any) -> bool:
        return self._pending_token > 0 or is_at_scroll_end(
            widget, tolerance=self.tolerance
        )

    def scroll_if_following(self, app: App[Any], widget: Any, follow: bool) -> None:
        if not follow:
            return
        self._pending_token += 1
        token = self._pending_token
        widget.scroll_end(animate=False, immediate=True, x_axis=False)

        def _finish() -> None:
            widget.scroll_end(animate=False, immediate=True, x_axis=False)
            if self._pending_token == token:
                self._pending_token = 0

        def _after_refresh() -> None:
            widget.scroll_end(animate=False, immediate=True, x_axis=False)
            pending_layout = (
                not getattr(widget, "_size_known", True)
                or bool(getattr(widget, "_deferred_renders", None))
                or not is_at_scroll_end(widget, tolerance=0.0)
            )
            if pending_layout:
                app.call_after_refresh(_finish)
            elif self._pending_token == token:
                self._pending_token = 0

        app.call_after_refresh(_after_refresh)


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


def detect_url_actions(url: str) -> UrlDetection:
    """Inspect an Instagram URL and return which ig_*_auto actions apply."""
    raw = (url or "").strip()
    if not raw:
        return UrlDetection(
            kind="invalid",
            candidates=(),
            message="Enter an Instagram URL (home, profile, /reels/, /saved/..., /stories/, or /stories/highlights/<id>/).",
        )
    parsed = urllib.parse.urlsplit(raw)
    host = parsed.netloc.lower()
    if "instagram.com" not in host:
        return UrlDetection(
            kind="invalid",
            candidates=(),
            message="Not an instagram.com URL.",
        )
    if LOGIN_RE.search(parsed.path):
        return UrlDetection(
            kind="invalid",
            candidates=(),
            message="Login/challenge URLs cannot be automated directly.",
        )

    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return UrlDetection(
            kind="home",
            candidates=("stories",),
            message="Detected Instagram Home — will download available stories (ig_stories_auto.py).",
        )
    if parts[0].lower() == "stories":
        if len(parts) >= 3 and parts[1].lower() == "highlights" and parts[2].isdigit():
            return UrlDetection(
                kind="highlight",
                candidates=("highlights",),
                message=f"Detected specific highlight ({parts[2]}) — will run ig_highlights_auto.py.",
            )
        if len(parts) >= 2:
            return UrlDetection(
                kind="stories",
                candidates=("stories",),
                message=f"Detected stories URL (@{parts[1]}) — will run ig_stories_auto.py.",
            )
        return UrlDetection(
            kind="invalid",
            candidates=(),
            message="Incomplete /stories/ URL.",
        )
    if (
        len(parts) >= 3
        and parts[0].lower() not in RESERVED_PATHS
        and parts[1].lower() == "saved"
    ):
        saved_label = "/".join(parts[2:])
        return UrlDetection(
            kind="saved",
            candidates=("posts",),
            message=f"Detected Saved collection (@{parts[0]} / {saved_label}) — will run ig_posts_auto.py.",
        )
    if (
        len(parts) == 2
        and parts[0].lower() not in RESERVED_PATHS
        and parts[1].lower() == "reels"
    ):
        return UrlDetection(
            kind="reels",
            candidates=("reels",),
            message=f"Detected Reels URL (@{parts[0]}) — will run ig_reels_auto.py.",
        )
    if len(parts) == 1 and parts[0].lower() not in RESERVED_PATHS:
        return UrlDetection(
            kind="profile",
            candidates=("posts", "reels", "highlights", "stories"),
            message=f"Detected profile (@{parts[0]}) — choose what to download below.",
        )
    return UrlDetection(
        kind="invalid",
        candidates=(),
        message="Unsupported Instagram URL shape. Use home, profile, /reels/, /saved/..., /stories/, or /stories/highlights/<id>/.",
    )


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


def extract_username_for_checkpoint(url: str) -> str | None:
    """Return the Instagram username for a profile or /reels/ URL, if any."""
    parsed = urllib.parse.urlsplit((url or "").strip())
    if "instagram.com" not in parsed.netloc.lower():
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts or parts[0].lower() in RESERVED_PATHS:
        return None
    if len(parts) == 1 or (len(parts) == 2 and parts[1].lower() == "reels"):
        return parts[0]
    return None


def extract_saved_key_for_checkpoint(url: str) -> tuple[str, str] | None:
    """Return (username, saved_collection_key) for an Instagram /<user>/saved/<...> URL."""
    parsed = urllib.parse.urlsplit((url or "").strip())
    if "instagram.com" not in parsed.netloc.lower():
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if (
        len(parts) >= 3
        and parts[0].lower() not in RESERVED_PATHS
        and parts[1].lower() == "saved"
    ):
        return parts[0], "/".join(parts[2:])
    return None


def inspect_checkpoint(
    action_key: str | None, url: str, state_dir: Path = DEFAULT_STATE_DIR
) -> dict[str, Any] | None:
    """Return checkpoint metadata if a saved pause/resume checkpoint exists."""
    if action_key not in PAUSABLE_ACTIONS:
        return None
    saved_target = (
        extract_saved_key_for_checkpoint(url) if action_key == "posts" else None
    )
    if saved_target is not None:
        safe_user = re.sub(r"[^a-zA-Z0-9._-]", "_", saved_target[0].lower())
        safe_saved = re.sub(r"[^a-zA-Z0-9._-]", "_", saved_target[1].lower())
        cp_path = state_dir / f"saved_{safe_user}_{safe_saved}.json"
    else:
        username = extract_username_for_checkpoint(url)
        if not username:
            return None
        safe_user = re.sub(r"[^a-zA-Z0-9._-]", "_", username.lower())
        cp_path = state_dir / f"{action_key}_{safe_user}.json"
    if not cp_path.is_file():
        return None
    try:
        data = json.loads(cp_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("completed_codes"), list):
        return None
    return profile_scan.repair_legacy_checkpoint(data)


def build_child_command(
    action: ActionSpec,
    *,
    url: str,
    env_file: Path,
    verbose: bool,
    dry_run: bool,
    fresh: bool = False,
    reload_extension: bool = False,
    scan_mode: str = "as-you-go",
    pacing: DownloadPacing = DEFAULT_PACING,
) -> list[str]:
    """Build the `uv run` command for the selected ig_*_auto.py script."""
    cmd = [
        "uv",
        "run",
        str(SCRIPT_DIR / action.script_name),
        "--url",
        url.strip(),
        "--env-file",
        str(env_file),
    ]
    if action.key in PAUSABLE_ACTIONS:
        cmd.extend(("--scan-mode", scan_mode))
        if pacing.batch_size is not None:
            cmd.extend(("--batch-size", str(pacing.batch_size)))
        if (
            pacing.item_delay_min != DEFAULT_PACING.item_delay_min
            or os.environ.get("IG_ITEM_DELAY_MIN", "").strip()
        ):
            cmd.extend(("--item-delay-min", str(pacing.item_delay_min)))
        if (
            pacing.item_delay_max != DEFAULT_PACING.item_delay_max
            or os.environ.get("IG_ITEM_DELAY_MAX", "").strip()
        ):
            cmd.extend(("--item-delay-max", str(pacing.item_delay_max)))
        if (
            pacing.delay_min != DEFAULT_PACING.delay_min
            or os.environ.get("IG_DELAY_MIN", "").strip()
        ):
            cmd.extend(("--delay-min", str(pacing.delay_min)))
        if (
            pacing.delay_max != DEFAULT_PACING.delay_max
            or os.environ.get("IG_DELAY_MAX", "").strip()
        ):
            cmd.extend(("--delay-max", str(pacing.delay_max)))
    if reload_extension:
        cmd.append("--reload-chrome-extension")
    if verbose:
        cmd.append("--verbose")
    if dry_run:
        cmd.append("--dry-run")
    if fresh and action.key in PAUSABLE_ACTIONS:
        cmd.append("--fresh")
    return cmd


class IgAutoApp(App[int]):
    """Textual TUI for launching and monitoring Instagram automation scripts."""

    TITLE = "Instagram Auto-Downloader"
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
    #detection-msg {
        margin: 1 0;
        padding: 0 1;
        border: round $primary;
    }
    #detection-msg.error {
        border: round $error;
        color: $error;
    }
    #checkpoint-info {
        margin: 0 0 1 0;
        padding: 0 1;
        border: round $warning;
        color: $warning;
    }
    #action-group {
        height: auto;
        margin-bottom: 1;
    }
    .pacing-range {
        height: auto;
    }
    .pacing-range Input {
        width: 1fr;
    }
    #pacing-error {
        color: $error;
        height: auto;
        margin-bottom: 1;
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
        ("q", "quit_app", "Quit"),
        ("p", "pause_run", "Pause"),
        ("s", "stop_run", "Stop"),
        ("r", "new_run", "New Run"),
    ]

    def __init__(
        self,
        *,
        initial_url: str = "",
        reload_extension: bool = False,
        scan_mode: str = "as-you-go",
        pacing: DownloadPacing | None = None,
        env_file: Path = DEFAULT_ENV_FILE,
        state_dir: Path = DEFAULT_STATE_DIR,
    ) -> None:
        super().__init__()
        self.reload_extension = reload_extension
        self.env_file = env_file
        self.state_dir = state_dir
        self.scan_mode = scan_mode
        self.pause_requested: bool = False
        self.env_values = load_dotenv_dict(env_file)
        self.initial_pacing = (
            pacing
            if pacing is not None
            else DownloadPacing.from_env(self.env_values | os.environ)
        )
        self._saved_pacing: DownloadPacing = self.initial_pacing
        self.initial_url = (
            initial_url.strip()
            or os.environ.get("IG_URL", "").strip()
            or self.env_values.get("IG_URL", "").strip()
            or os.environ.get("URL", "").strip()
            or self.env_values.get("URL", "").strip()
        )
        self.current_detection = detect_url_actions(
            resolve_effective_url(self.initial_url)
        )
        self.selected_action_key: str | None = (
            self.current_detection.candidates[0]
            if self.current_detection.candidates
            else None
        )
        self.proc: asyncio.subprocess.Process | None = None
        self.proc_pgid: int | None = None
        self.stopping: bool = False
        self.active_action: ActionSpec | None = None
        self.active_verbose: bool = False
        self.run_started_at: float = 0.0
        self.log_offset: int = 0
        self.log_text_chunks: list[str] = []
        self.last_summary_text: str = ""
        self.exit_code: int = 0
        self._log_tail = StickyScroll()
        self._summary_tail = StickyScroll()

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
        cdp_port_val = (
            os.environ.get("IG_CDP_PORT", "").strip()
            or self.env_values.get("IG_CDP_PORT", "").strip()
            or os.environ.get("CDP_PORT", "").strip()
            or self.env_values.get("CDP_PORT", "").strip()
            or "9222"
        )
        env_summary = (
            f".env: {self.env_file.name} ({'loaded' if self.env_file.is_file() else 'not found'})  |  "
            f"Discord webhook: {'configured' if webhook_set else 'disabled'}  |  "
            f"Chrome profile: {profile_val}  |  CDP port: {cdp_port_val}"
        )

        yield Header()

        with VerticalScroll(id="setup-view"):
            yield Static(env_summary, id="env-info")
            yield Label("Instagram URL", classes="section-title")
            yield Input(
                value=self.initial_url,
                placeholder=DEFAULT_URL,
                id="url-input",
            )
            yield Static(self.current_detection.message, id="detection-msg")
            yield Static("", id="checkpoint-info", classes="hidden")

            with Vertical(id="action-group"):
                yield Label("Choose action for this profile", classes="section-title")
                with RadioSet(id="action-set"):
                    yield RadioButton(
                        ACTIONS["posts"].label, id="act-posts", value=True
                    )
                    yield RadioButton(ACTIONS["reels"].label, id="act-reels")
                    yield RadioButton(ACTIONS["highlights"].label, id="act-highlights")
                    yield RadioButton(ACTIONS["stories"].label, id="act-stories")

            yield Checkbox(
                "Start fresh (ignore saved checkpoint for this profile)",
                id="fresh-cb",
                classes="hidden",
            )

            yield Select(
                profile_scan.SCAN_OPTIONS,
                value=self.scan_mode,
                allow_blank=False,
                id="scan-mode",
            )
            with Collapsible(title="Download pacing", collapsed=True, id="pacing"):
                yield Label("Items per batch (blank = visual grid row)")
                yield Input(
                    str(self.initial_pacing.batch_size)
                    if self.initial_pacing.batch_size is not None
                    else "",
                    placeholder="Visual grid row",
                    type="integer",
                    id="batch-size",
                )
                yield Label("Download delay in seconds (min / max)")
                with Horizontal(classes="pacing-range"):
                    yield Input(
                        str(self.initial_pacing.item_delay_min),
                        type="integer",
                        id="item-delay-min",
                    )
                    yield Input(
                        str(self.initial_pacing.item_delay_max),
                        type="integer",
                        id="item-delay-max",
                    )
                yield Label("Batch delay in minutes (min / max)")
                with Horizontal(classes="pacing-range"):
                    yield Input(
                        str(self.initial_pacing.delay_min),
                        type="integer",
                        id="delay-min",
                    )
                    yield Input(
                        str(self.initial_pacing.delay_max),
                        type="integer",
                        id="delay-max",
                    )
            yield Static("", id="pacing-error", classes="hidden", markup=False)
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
                "Dry run (preview without downloading or posting to Discord)",
                id="dry-run-cb",
            )

            with Horizontal(id="button-row"):
                yield Button("Start", variant="primary", id="start-btn")
                yield Button("Quit", variant="default", id="quit-btn")

        with Vertical(id="run-view", classes="hidden"):
            yield Static("Ready.", id="run-status")
            with Horizontal(id="run-controls"):
                yield Button(
                    "Pause after row (p)",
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
                        min_width=1,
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
        self._refresh_detection(self.initial_url)
        self.query_one("#url-input", Input).focus()
        self.set_interval(0.5, self._poll_run)

    def _refresh_detection(self, url: str) -> None:
        raw = (url or "").strip()
        effective_url = resolve_effective_url(raw)
        det = detect_url_actions(effective_url)
        self.current_detection = det
        msg_widget = self.query_one("#detection-msg", Static)
        if not raw:
            msg_widget.update(
                f"Default URL ({DEFAULT_URL}) — will download available stories "
                "(ig_stories_auto.py). Paste any Instagram URL to override."
            )
        else:
            msg_widget.update(det.message)
        msg_widget.set_class(det.kind == "invalid", "error")

        action_group = self.query_one("#action-group", Vertical)
        show_picker = det.kind == "profile"
        action_group.set_class(not show_picker, "hidden")

        if show_picker:
            action_set = self.query_one("#action-set", RadioSet)
            pressed = action_set.pressed_button
            if pressed and pressed.id and pressed.id.startswith("act-"):
                self.selected_action_key = pressed.id.removeprefix("act-")
            else:
                self.selected_action_key = "posts"
        elif det.candidates:
            self.selected_action_key = det.candidates[0]
        else:
            self.selected_action_key = None

        self._refresh_checkpoint_banner(effective_url)

    def _read_pacing(self) -> DownloadPacing:
        raw_batch = self.query_one("#batch-size", Input).value.strip()
        try:
            batch_size = int(raw_batch) if raw_batch else None
        except ValueError as err:
            raise ValueError(
                "Enter whole numbers for the download pacing settings."
            ) from err
        values: dict[str, int | None] = {"batch_size": batch_size}
        for name in ("item_delay_min", "item_delay_max", "delay_min", "delay_max"):
            option = name.replace("_", "-")
            raw = self.query_one(f"#{option}", Input).value.strip()
            default = getattr(DEFAULT_PACING, name)
            try:
                values[name] = int(raw) if raw else default
            except ValueError as err:
                raise ValueError(
                    "Enter whole numbers for the download pacing settings."
                ) from err
        return DownloadPacing(
            batch_size=values["batch_size"],
            item_delay_min=int(values["item_delay_min"]),  # type: ignore[arg-type]
            item_delay_max=int(values["item_delay_max"]),  # type: ignore[arg-type]
            delay_min=int(values["delay_min"]),  # type: ignore[arg-type]
            delay_max=int(values["delay_max"]),  # type: ignore[arg-type]
        )

    def _refresh_pacing_validation(self) -> None:
        is_pausable = self.selected_action_key in PAUSABLE_ACTIONS
        error_widget = self.query_one("#pacing-error", Static)
        pacing_error = ""
        if is_pausable:
            try:
                self._read_pacing()
            except ValueError as err:
                pacing_error = str(err)
        error_widget.update(pacing_error)
        error_widget.set_class(not pacing_error, "hidden")
        self.query_one("#start-btn", Button).disabled = (
            self.selected_action_key is None or bool(pacing_error)
        )

    def _refresh_checkpoint_banner(self, effective_url: str) -> None:
        is_pausable = self.selected_action_key in PAUSABLE_ACTIONS
        self.query_one("#scan-mode").set_class(not is_pausable, "hidden")
        self.query_one("#pacing").set_class(not is_pausable, "hidden")
        self._refresh_pacing_validation()
        cp = inspect_checkpoint(
            self.selected_action_key, effective_url, state_dir=self.state_dir
        )
        banner = self.query_one("#checkpoint-info", Static)
        fresh_cb = self.query_one("#fresh-cb", Checkbox)
        if cp is None:
            banner.update("")
            banner.add_class("hidden")
            fresh_cb.value = False
            fresh_cb.add_class("hidden")
            return
        completed_n = len(cp.get("completed_codes", []))
        failed_n = len(cp.get("failed_codes", []))
        status = cp.get("status", "paused")
        updated = cp.get("updated_at", "")
        noun = "reel(s)" if self.selected_action_key == "reels" else "post(s)"
        retry_note = f", {failed_n} failed to retry" if failed_n else ""
        when_note = f" on {updated}" if updated else ""
        banner.update(
            f"Saved checkpoint ({status}{when_note}): {completed_n} {noun} already downloaded"
            f"{retry_note} — will resume automatically."
        )
        banner.remove_class("hidden")
        fresh_cb.remove_class("hidden")

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "url-input":
            self._refresh_detection(event.value)
        elif event.input.id in PACING_INPUT_IDS:
            self._refresh_pacing_validation()

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        if event.radio_set.id == "action-set" and event.pressed.id:
            self.selected_action_key = event.pressed.id.removeprefix("act-")
            raw_url = self.query_one("#url-input", Input).value
            self._refresh_checkpoint_banner(resolve_effective_url(raw_url))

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
        if btn_id == "start-btn":
            await self._start_selected_run()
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

    async def _start_selected_run(self) -> None:
        if self.proc is not None and self.proc.returncode is None:
            return
        raw_url = self.query_one("#url-input", Input).value
        url = resolve_effective_url(raw_url)
        self._refresh_detection(raw_url)
        if not self.selected_action_key:
            return

        action = ACTIONS[self.selected_action_key]
        pacing = DEFAULT_PACING
        if action.key in PAUSABLE_ACTIONS:
            try:
                pacing = self._read_pacing()
            except ValueError:
                self._refresh_pacing_validation()
                return
            if pacing != self._saved_pacing:
                updates = pacing.to_env_updates()
                try:
                    if profile_scan.update_dotenv_values(self.env_file, updates):
                        self.env_values.update(updates)
                        self.notify(
                            f"Saved download pacing to {self.env_file.name}.",
                            timeout=3,
                        )
                    self._saved_pacing = pacing
                except OSError as err:
                    self.notify(
                        f"Could not save download pacing to {self.env_file.name}: {err}",
                        severity="warning",
                        timeout=5,
                    )
        mode_set = self.query_one("#mode-set", RadioSet)
        verbose = (
            mode_set.pressed_button is not None
            and mode_set.pressed_button.id == "mode-verbose"
        )
        dry_run = self.query_one("#dry-run-cb", Checkbox).value
        fresh_cb = self.query_one("#fresh-cb", Checkbox)
        fresh = (not fresh_cb.has_class("hidden")) and fresh_cb.value

        self.active_action = action
        self.active_verbose = verbose
        self.pause_requested = False
        self.run_started_at = time.monotonic()
        self.log_offset = 0
        self.log_text_chunks = []
        self.last_summary_text = ""
        self._log_tail.reset()
        self._summary_tail.reset()

        # Switch views and configure split vs single pane
        self.query_one("#setup-view").add_class("hidden")
        self.query_one("#run-view").remove_class("hidden")

        log_pane = self.query_one("#log-pane", Vertical)
        summary_pane = self.query_one("#summary-pane", Vertical)
        log_pane.border_title = f"Live Log — {action.log_name}"
        summary_pane.border_title = f"Live Summary — {action.summary_name}"
        log_pane.set_class(not verbose, "hidden")

        log_stream = self.query_one("#log-stream", RichLog)
        log_stream.clear()
        summary_scroll = self.query_one("#summary-scroll", VerticalScroll)
        summary_scroll.scroll_home(animate=False)
        self.query_one("#summary-content", Static).update(
            f"Starting {action.script_name}..."
        )
        pause_btn = self.query_one("#pause-btn", Button)
        is_pausable = action.key in PAUSABLE_ACTIONS and hasattr(signal, "SIGUSR1")
        pause_btn.label = (
            "Pause after batch (p)"
            if pacing.batch_size is not None
            else "Pause after row (p)"
        )
        pause_btn.set_class(not is_pausable, "hidden")
        pause_btn.disabled = not is_pausable
        self.query_one("#stop-btn", Button).disabled = False
        self.query_one("#new-run-btn", Button).disabled = True

        cmd = build_child_command(
            action,
            url=url,
            env_file=self.env_file,
            verbose=verbose,
            dry_run=dry_run,
            fresh=fresh,
            reload_extension=self.reload_extension,
            scan_mode=str(self.query_one("#scan-mode", Select).value),
            pacing=pacing,
        )
        mode_label = "verbose" if verbose else "silent"
        dry_label = " [dry-run]" if dry_run else ""
        fresh_label = " [fresh]" if fresh else ""
        self.query_one("#run-status", Static).update(
            f"Running {action.script_name} ({mode_label}{dry_label}{fresh_label}) — {url}"
        )

        # Clear stale log/summary read offsets before spawning
        log_path = SCRIPT_DIR / action.log_name
        summary_path = SCRIPT_DIR / action.summary_name
        self._pre_run_log_mtime = (
            log_path.stat().st_mtime if log_path.is_file() else 0.0
        )
        self._pre_run_summary_mtime = (
            summary_path.stat().st_mtime if summary_path.is_file() else 0.0
        )

        child_env = None
        if (
            action.key in PAUSABLE_ACTIONS
            and pacing.batch_size is None
            and "IG_BATCH_SIZE" in os.environ
        ):
            child_env = {**os.environ, "IG_BATCH_SIZE": ""}

        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )
        self.proc_pgid = self.proc.pid
        self.stopping = False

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
        """Stop the child process and every descendant in its process group."""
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

    def _poll_run(self) -> None:
        if self.active_action is None:
            return
        log_path = SCRIPT_DIR / self.active_action.log_name
        summary_path = SCRIPT_DIR / self.active_action.summary_name

        if self.active_verbose and log_path.is_file():
            try:
                st = log_path.stat()
                if st.st_mtime >= self._pre_run_log_mtime:
                    if st.st_size < self.log_offset:
                        self.log_offset = 0
                        self.log_text_chunks = []
                    if st.st_size > self.log_offset:
                        with log_path.open(
                            "r", encoding="utf-8", errors="replace"
                        ) as fh:
                            fh.seek(self.log_offset)
                            chunk = fh.read()
                            self.log_offset = fh.tell()
                        if chunk:
                            self.log_text_chunks.append(chunk)
                            log_stream = self.query_one("#log-stream", RichLog)
                            should_scroll = self._log_tail.should_follow(log_stream)
                            for line in chunk.splitlines():
                                log_stream.write(line, scroll_end=False)
                            self._log_tail.scroll_if_following(
                                self, log_stream, should_scroll
                            )
            except OSError:
                pass

        if summary_path.is_file():
            try:
                st = summary_path.stat()
                if st.st_mtime >= self._pre_run_summary_mtime:
                    text = summary_path.read_text(encoding="utf-8", errors="replace")
                    if text != self.last_summary_text:
                        summary_scroll = self.query_one(
                            "#summary-scroll", VerticalScroll
                        )
                        should_scroll = self._summary_tail.should_follow(summary_scroll)
                        self.last_summary_text = text
                        self.query_one("#summary-content", Static).update(text)
                        self._summary_tail.scroll_if_following(
                            self, summary_scroll, should_scroll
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
                if self.stopping:
                    verb = "Stopped"
                elif self.pause_requested and rc == 0:
                    verb = "Paused"
                else:
                    verb = "Finished"
                status_text = f"{verb} {self.active_action.script_name} — exit code {rc} ({elapsed}s)"
                self.query_one("#run-status", Static).update(status_text)
                self.query_one("#pause-btn", Button).disabled = True
                self.query_one("#stop-btn", Button).disabled = True
                self.query_one("#new-run-btn", Button).disabled = False
                self.proc = None
                self.proc_pgid = None
                self.stopping = False
            elif not self.stopping:
                mode_label = "verbose" if self.active_verbose else "silent"
                pause_suffix = (
                    " — pausing after current row..." if self.pause_requested else ""
                )
                self.query_one("#run-status", Static).update(
                    f"Running {self.active_action.script_name} ({mode_label}) — {elapsed}s elapsed{pause_suffix}"
                )

    async def action_pause_run(self) -> None:
        if (
            self.proc is None
            or self.proc.returncode is not None
            or self.active_action is None
            or self.active_action.key not in PAUSABLE_ACTIONS
            or not hasattr(signal, "SIGUSR1")
            or self.pause_requested
            or self.stopping
        ):
            return
        try:
            os.killpg(self.proc.pid, signal.SIGUSR1)
        except ProcessLookupError:
            return
        self.pause_requested = True
        self.query_one("#pause-btn", Button).disabled = True
        self.query_one("#run-status", Static).update(
            "Pause requested — finishing current row and saving checkpoint..."
        )

    async def action_stop_run(self) -> None:
        if self.proc is None or self.stopping:
            return
        self.stopping = True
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
        self.active_action = None
        self.pause_requested = False
        self.stopping = False
        self.query_one("#run-view").add_class("hidden")
        self.query_one("#setup-view").remove_class("hidden")
        raw_url = self.query_one("#url-input", Input).value
        self._refresh_detection(raw_url)

    async def action_quit_app(self) -> None:
        if self.proc is not None or self.proc_pgid is not None:
            await self._terminate_child_group(graceful_timeout=3.0)
        self.exit(self.exit_code)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Interactive Textual TUI launcher for Instagram Media Downloader scripts."
    )
    parser.add_argument(
        "--url",
        default="",
        help="Optional initial Instagram URL to pre-fill in the TUI.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help=f"Path to .env file (default: {DEFAULT_ENV_FILE}).",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--launch-browser",
        action="store_true",
        help="open the configured Chrome profile and exit when its last window closes",
    )
    modes.add_argument(
        "--login",
        action="store_true",
        help="check Instagram sign-in in Chrome and exit",
    )
    profile_scan.add_scan_mode(parser)
    add_pacing_arguments(parser)
    add_reload_argument(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.launch_browser:
        return launch_browser(
            "ig", args.env_file, reload_extension=args.reload_chrome_extension
        )
    if args.login:
        return launch_login_check(
            "ig", args.env_file, reload_extension=args.reload_chrome_extension
        )
    env_values = load_dotenv_dict(args.env_file) | os.environ
    try:
        pacing = DownloadPacing.from_env(env_values, args)
    except ValueError as err:
        parser.error(str(err))
    app = IgAutoApp(
        reload_extension=args.reload_chrome_extension,
        initial_url=args.url,
        env_file=args.env_file,
        scan_mode=args.scan_mode,
        pacing=pacing,
    )
    result = app.run()
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    sys.exit(main())
