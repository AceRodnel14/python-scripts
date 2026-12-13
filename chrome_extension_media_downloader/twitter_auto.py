#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["textual>=1,<2"]
# ///
"""Launch the X media downloader with a live log and summary."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar
from urllib.parse import urlsplit

from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    Select,
    Static,
)

if __package__:
    from . import ig_auto, twitter_posts_auto
    from .extension_settings import add_reload_argument
    from .login_check import launch_browser, launch_login_check
else:
    import ig_auto
    import twitter_posts_auto
    from extension_settings import add_reload_argument
    from login_check import launch_browser, launch_login_check


class TwitterAutoApp(App[int]):
    TITLE = "X Media Downloader"
    BINDINGS: ClassVar[list[BindingType]] = [
        ("p", "pause_run", "Pause"),
        ("s", "stop_run", "Stop"),
        ("r", "new_run", "New Run"),
        ("q", "quit_app", "Quit"),
        Binding("ctrl+c", "quit_app", show=False),
    ]
    CSS = """
    #setup-view { height: 1fr; padding: 1 2; }
    #env-info { color: $text-muted; margin-bottom: 1; }
    #url-note { color: $text-muted; height: auto; }
    #setup-view Label { margin-top: 1; }
    #checkpoint-controls { height: auto; align: left middle; }
    #checkpoint-info { width: 1fr; height: auto; padding-left: 1; }
    #run-limits, #scan-options { height: auto; }
    .setup-option { height: auto; width: 1fr; margin-right: 1; }
    .pacing-range { height: auto; }
    .pacing-range Input { width: 1fr; }
    #setup-controls, #run-controls { height: auto; margin: 1 0; }
    #setup-controls { dock: bottom; }
    #setup-controls Button, #run-controls Button { margin-right: 1; }
    #validation { color: $error; height: auto; }
    #run-view { height: 1fr; padding: 0 1; }
    #run-status { height: auto; background: $boost; padding: 0 1; margin-bottom: 1; }
    #panes { height: 1fr; }
    .pane { height: 1fr; width: 1fr; border: round $primary; }
    .pane-header { height: auto; padding: 0 1; margin-bottom: 1; align: right middle; }
    .copy-btn { min-width: 18; height: 1; border: none; }
    #log-pane { margin-right: 1; }
    #log-stream, #summary-scroll { height: 1fr; padding: 0 1; }
    .hidden { display: none; }
    """

    def __init__(
        self,
        output_dir: Path = twitter_posts_auto.SCRIPT_DIR,
        *,
        pause_file: Path | None = None,
        env_file: Path | None = None,
        initial_url: str = "",
        reload_extension: bool = False,
        max_posts: int | None = None,
        limit: int | None = None,
        scan_source: str = "posts",
        media_type: str = "both",
        scan_mode: str = "as-you-go",
        follow_thread: bool = False,
        pacing: twitter_posts_auto.DownloadPacing | None = None,
    ) -> None:
        super().__init__()
        self.reload_extension = reload_extension
        self.env_file = env_file if env_file is not None else ig_auto.DEFAULT_ENV_FILE
        self.settings = ig_auto.load_dotenv_dict(self.env_file) | os.environ
        self.initial_url = initial_url or self.settings.get("X_URL", "")
        self.initial_max_posts = str(max_posts) if max_posts is not None else ""
        self.initial_limit = str(limit) if limit is not None else ""
        self.initial_scan_source = scan_source
        self.initial_media_type = media_type
        self.initial_scan_mode = scan_mode
        self.initial_follow_thread = follow_thread
        self.initial_pacing = (
            pacing
            if pacing is not None
            else twitter_posts_auto.DownloadPacing.from_env(self.settings)
        )
        self._saved_pacing = self.initial_pacing
        self.log_file = output_dir / "twitter_posts_auto.log"
        self.summary_file = output_dir / "twitter_posts_auto_summary.txt"
        self.pause_file = pause_file if pause_file is not None else output_dir / "pause"
        self.proc: asyncio.subprocess.Process | None = None
        self.active_url = ""
        self.run_started_at = 0.0
        self.pause_requested = False
        self.log_offset = 0
        self.summary_text = ""
        self.show_log = True
        self.stopping = False
        self.exit_code = 0
        self._log_tail = ig_auto.StickyScroll()
        self._summary_tail = ig_auto.StickyScroll()

    def compose(self) -> ComposeResult:
        yield Header()
        with VerticalScroll(id="setup-view"):
            profile = (
                self.settings.get("X_CHROME_PROFILE_DIR")
                or self.settings.get("CHROME_PROFILE_DIR")
                or str(twitter_posts_auto.DEFAULT_PROFILE)
            )
            port = self.settings.get("X_CDP_PORT") or twitter_posts_auto.DEFAULT_PORT
            webhook = self.settings.get("X_DISCORD_WEBHOOK_URL") or self.settings.get(
                "DISCORD_WEBHOOK_URL"
            )
            yield Static(
                f"Chrome: {profile}  |  Port: {port}  |  Discord: {'configured' if webhook else 'disabled'}",
                id="env-info",
                markup=False,
            )
            yield Label(
                "X profile, search (/search?q=...), history (/i/history), post, photo, or video URL"
            )
            yield Input(
                self.initial_url,
                placeholder="https://x.com/HANDLE, https://x.com/search?q=..., or https://x.com/i/history",
                id="url-input",
            )
            yield Static("", id="url-note", classes="hidden", markup=False)
            with Horizontal(id="checkpoint-controls", classes="hidden"):
                yield Checkbox("Start fresh", id="fresh-cb")
                yield Static("", id="checkpoint-info", markup=False)
            with Horizontal(id="run-limits"):
                with Vertical(classes="setup-option"):
                    yield Label("Post limit")
                    yield Input(
                        self.initial_max_posts,
                        placeholder="All available posts",
                        type="integer",
                        id="post-limit",
                    )
                with Vertical(classes="setup-option"):
                    yield Label("Media file limit")
                    yield Input(
                        self.initial_limit,
                        placeholder="All files in selected posts",
                        type="integer",
                        id="photo-limit",
                    )
            with Horizontal(id="scan-options"):
                with Vertical(classes="setup-option"):
                    yield Label("Scan source")
                    yield Select(
                        [("Posts", "posts"), ("Media (Photos, then Videos)", "media")],
                        value=self.initial_scan_source,
                        allow_blank=False,
                        id="scan-source",
                    )
                with Vertical(classes="setup-option"):
                    yield Label("Download")
                    yield Select(
                        [
                            ("Photos and videos", "both"),
                            ("Photos only", "photos"),
                            ("Videos only", "videos"),
                        ],
                        value=self.initial_media_type,
                        allow_blank=False,
                        id="media-type",
                    )
                with Vertical(classes="setup-option"):
                    yield Label("Sequence")
                    yield Select(
                        twitter_posts_auto.profile_scan.SCAN_OPTIONS,
                        value=self.initial_scan_mode,
                        allow_blank=False,
                        id="scan-mode",
                    )
            with Collapsible(title="Download pacing", collapsed=True, id="pacing"):
                yield Label("Posts per batch")
                yield Input(
                    str(self.initial_pacing.batch_size), type="integer", id="batch-size"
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
            yield Checkbox("Include reposts with media", id="include-reposts")
            yield Checkbox(
                "Follow self-thread (start from top, stop on multiple replies)",
                value=self.initial_follow_thread,
                id="follow-thread",
            )
            yield Checkbox("Show live log alongside summary", value=True, id="show-log")
            yield Static("", id="validation", markup=False)
            with Horizontal(id="setup-controls"):
                yield Button("Start", id="start", variant="primary")
                yield Button("Quit", id="setup-quit")
        with Vertical(id="run-view", classes="hidden"):
            yield Static("", id="run-status", markup=False)
            with Horizontal(id="run-controls"):
                yield Button("Pause after download (p)", id="pause", variant="warning")
                yield Button("Stop (s)", id="stop", variant="error")
                yield Button("New Run (r)", id="new-run", variant="primary")
                yield Button("Quit (q)", id="run-quit")
            with Horizontal(id="panes"):
                with Vertical(id="log-pane", classes="pane"):
                    with Horizontal(classes="pane-header"):
                        yield Button(
                            "Copy Log to Clipboard",
                            id="copy-log",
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
                with Vertical(id="summary-pane", classes="pane"):
                    with Horizontal(classes="pane-header"):
                        yield Button(
                            "Copy Summary to Clipboard",
                            id="copy-summary",
                            classes="copy-btn",
                        )
                    with VerticalScroll(id="summary-scroll"):
                        yield Static(
                            "Waiting for summary…", id="summary-content", markup=False
                        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#log-pane").border_title = f"Live Log — {self.log_file.name}"
        self.query_one(
            "#summary-pane"
        ).border_title = f"Live Summary — {self.summary_file.name}"
        self.query_one("#url-input", Input).focus()
        self._validate_setup()
        self.set_interval(0.25, self._poll_run)

    def _read_pacing(self) -> twitter_posts_auto.DownloadPacing:
        pacing_values = {}
        for name in twitter_posts_auto.PACING_ARGUMENTS:
            option = name.replace("_", "-")
            value = self.query_one(f"#{option}", Input).value.strip()
            default = getattr(twitter_posts_auto.DEFAULT_PACING, name)
            try:
                pacing_values[name] = int(value) if value else default
            except ValueError as err:
                raise ValueError(
                    "Enter whole numbers for the download pacing settings."
                ) from err
        return twitter_posts_auto.DownloadPacing(**pacing_values)

    def _read_setup(self) -> tuple[str, list[str]]:
        raw_url = self.query_one("#url-input", Input).value.strip()
        if not raw_url:
            raise ValueError(
                "Enter an X profile, search (/search?q=...), history (/i/history), post, photo, or video URL."
            )
        url = twitter_posts_auto.normalize_target(raw_url)
        flags = ["--reload-chrome-extension"] if self.reload_extension else []
        for input_id, flag, name in (
            ("post-limit", "--max-posts", "Post limit"),
            ("photo-limit", "--limit", "Media file limit"),
        ):
            value = self.query_one(f"#{input_id}", Input).value.strip()
            if value:
                if not value.isdecimal() or int(value) < 1:
                    raise ValueError(f"{name} must be a positive integer.")
                flags.extend((flag, value))
        media_type = self.query_one("#media-type", Select).value
        if media_type in ("photos", "videos"):
            flags.extend(("--media-type", str(media_type)))
        is_history = twitter_posts_auto.is_history_url(url)
        is_search = twitter_posts_auto.is_search_url(url)
        post_match = twitter_posts_auto.POST_PATH.fullmatch(urlsplit(url).path)
        if (
            is_history
            or is_search
            or (post_match is not None and post_match[3] is None)
        ):
            if self.query_one("#follow-thread", Checkbox).value:
                flags.append("--thread")
        if (is_history or is_search) and self.query_one("#fresh-cb", Checkbox).value:
            flags.append("--fresh")
        if is_search:
            mode = self.query_one("#scan-mode", Select).value
            if mode == "full-first":
                flags.extend(("--scan-mode", str(mode)))
        if twitter_posts_auto.profile_handle(url) is not None:
            mode = self.query_one("#scan-mode", Select).value
            if mode == "full-first":
                flags.extend(("--scan-mode", str(mode)))
            source = self.query_one("#scan-source", Select).value
            if source == "media":
                flags.extend(("--scan-source", "media"))
            elif self.query_one("#include-reposts", Checkbox).value:
                flags.append("--include-reposts")
            if self.query_one("#fresh-cb", Checkbox).value:
                flags.append("--fresh")
        pacing = self._read_pacing()
        for name in twitter_posts_auto.PACING_ARGUMENTS:
            option = name.replace("_", "-")
            default = getattr(twitter_posts_auto.DEFAULT_PACING, name)
            value = getattr(pacing, name)
            if value != default or os.environ.get(f"X_{name.upper()}", "").strip():
                flags.extend((f"--{option}", str(value)))
        return url, flags

    def _validate_setup(self) -> None:
        raw_url = self.query_one("#url-input", Input).value.strip()
        try:
            url, _ = self._read_setup()
        except ValueError as err:
            message = str(err)
            url = ""
            handle = None
            post = None
            is_history = False
            search_q = None
        else:
            message = ""
            path = urlsplit(url).path
            handle = twitter_posts_auto.profile_handle(url)
            post = twitter_posts_auto.POST_PATH.fullmatch(path)
            is_history = twitter_posts_auto.HISTORY_PATH.fullmatch(path) is not None
            search_q = twitter_posts_auto.search_query(url)
        is_search = search_q is not None
        self.query_one("#validation", Static).update(message)
        url_note = self.query_one("#url-note", Static)
        if is_search and search_q is not None:
            note = f"Search query: {search_q}"
            if url != raw_url:
                note += f"  |  Updated URL (f=media): {url}"
            url_note.update(note)
            url_note.remove_class("hidden")
        else:
            url_note.update("")
            url_note.add_class("hidden")
        source = self.query_one("#scan-source", Select)
        source.disabled = handle is None
        scan_mode = self.query_one("#scan-mode", Select)
        if is_history and scan_mode.value != "as-you-go":
            scan_mode.value = "as-you-go"
        scan_mode.disabled = handle is None and not is_search
        self.query_one("#include-reposts", Checkbox).disabled = (
            handle is None or source.value == "media"
        )
        self.query_one("#follow-thread", Checkbox).disabled = not (
            is_history or is_search or (post is not None and post[3] is None)
        )
        can_start = self._refresh_checkpoint_controls(
            handle,
            is_history=is_history,
            search_query=search_q,
        )
        self.query_one("#start", Button).disabled = bool(message) or not can_start

    def _refresh_checkpoint_controls(
        self,
        handle: str | None,
        *,
        is_history: bool = False,
        search_query: str | None = None,
    ) -> bool:
        has_checkpoint_scope = (
            handle is not None or is_history or search_query is not None
        )
        self.query_one("#checkpoint-controls").set_class(
            not has_checkpoint_scope, "hidden"
        )
        start = self.query_one("#start", Button)
        if not has_checkpoint_scope:
            start.label = "Start"
            return True

        fresh = self.query_one("#fresh-cb", Checkbox).value
        info = self.query_one("#checkpoint-info", Static)
        legacy_paths: tuple[Path, ...] = ()
        if is_history:
            path = twitter_posts_auto.history_checkpoint_path()
        elif search_query is not None:
            path = twitter_posts_auto.search_checkpoint_path(search_query)
        else:
            path = twitter_posts_auto.checkpoint_path(handle or "")
            legacy_paths = (twitter_posts_auto.legacy_checkpoint_path(handle or ""),)
        try:
            checkpoint = twitter_posts_auto.read_checkpoint(
                path, legacy_paths=legacy_paths
            )
        except (OSError, RuntimeError):
            info.update(
                "Saved progress could not be read. Select Start fresh to back it up and start over."
            )
            start.label = "Start fresh" if fresh else "Resume"
            return fresh

        if checkpoint is None:
            if is_history:
                empty_note = "No saved history progress yet."
            elif search_query is not None:
                empty_note = "No saved search progress yet."
            else:
                empty_note = "No saved progress yet."
            info.update(empty_note)
        elif fresh:
            info.update(
                "The previous checkpoint will be backed up when you start over."
            )
        else:
            media_type = str(self.query_one("#media-type", Select).value)
            kind = twitter_posts_auto.MEDIA_TYPES[media_type]
            ids = (
                checkpoint.media.keys()
                | checkpoint.posts.keys()
                | checkpoint.completed_kinds.keys()
            )
            completed = sum(checkpoint.is_complete(post_id, kind) for post_id in ids)
            if is_history:
                scope_label = "History progress"
            elif search_query is not None:
                scope_label = "Search progress"
            else:
                scope_label = "Account history"
            info.update(
                f"{scope_label} ({media_type}) · {completed} completed · {len(ids) - completed} to check"
            )
        start.label = (
            "Start fresh"
            if fresh
            else ("Resume" if checkpoint is not None else "Start")
        )
        return True

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "url-input":
            self.query_one("#fresh-cb", Checkbox).value = False
        self._validate_setup()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        if event.checkbox.id == "fresh-cb":
            self._validate_setup()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id in {"scan-source", "scan-mode", "media-type"}:
            self._validate_setup()

    def _command(self, url: str, flags: list[str]) -> list[str]:
        cmd = [
            "uv",
            "run",
            str(Path(twitter_posts_auto.__file__).resolve()),
            "--url",
            url,
            "--log-file",
            str(self.log_file),
            "--summary-file",
            str(self.summary_file),
            "--pause-file",
            str(self.pause_file),
            "--no-console-log",
        ]
        if self.show_log:
            cmd.append("--verbose")
        cmd.extend(flags)
        return cmd

    async def _start_run(self) -> None:
        if self.proc is not None or self.query_one("#start", Button).disabled:
            return
        url, flags = self._read_setup()
        pacing = self._read_pacing()
        if pacing != self._saved_pacing:
            updates = pacing.to_env_updates()
            try:
                if twitter_posts_auto.profile_scan.update_dotenv_values(
                    self.env_file, updates
                ):
                    self.settings.update(updates)
                    self.notify(
                        f"Saved download pacing to {self.env_file.name}.", timeout=3
                    )
                self._saved_pacing = pacing
            except OSError as err:
                self.notify(
                    f"Could not save download pacing to {self.env_file.name}: {err}",
                    severity="warning",
                    timeout=5,
                )
        url_input = self.query_one("#url-input", Input)
        if url_input.value.strip() != url:
            url_input.value = url
        self.show_log = self.query_one("#show-log", Checkbox).value
        self.active_url = url
        self.run_started_at = time.monotonic()
        self.pause_requested = False
        self.log_offset = 0
        self.summary_text = ""
        self.stopping = False
        self._log_tail.reset()
        self._summary_tail.reset()
        is_pausable = (
            twitter_posts_auto.profile_handle(url) is not None
            or twitter_posts_auto.is_history_url(url)
            or twitter_posts_auto.is_search_url(url)
            or "--thread" in flags
        )

        self.query_one("#setup-view").add_class("hidden")
        self.query_one("#run-view").remove_class("hidden")
        self.query_one("#log-pane").set_class(not self.show_log, "hidden")
        self.query_one("#log-stream", RichLog).clear()
        self.query_one("#summary-scroll", VerticalScroll).scroll_home(animate=False)
        self.query_one("#summary-content", Static).update("Waiting for summary…")
        mode_label = "verbose" if self.show_log else "silent"
        self.query_one("#run-status", Static).update(
            f"Running twitter_posts_auto.py ({mode_label}) — {url}"
        )
        self.query_one("#pause", Button).set_class(not is_pausable, "hidden")
        self.query_one("#pause", Button).disabled = not is_pausable
        self.query_one("#stop", Button).disabled = False
        self.query_one("#new-run", Button).disabled = True
        try:
            self.pause_file.unlink(missing_ok=True)
            self.summary_file.unlink(missing_ok=True)
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            self.log_file.write_bytes(b"")
            with self.log_file.open("ab") as log:
                self.proc = await asyncio.create_subprocess_exec(
                    *self._command(url, flags),
                    stdout=log,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                    stdin=asyncio.subprocess.DEVNULL,
                )
        except OSError as err:
            self.summary_text = f"Could not start the X downloader: {err}"
            self.query_one("#summary-content", Static).update(self.summary_text)
            self._finish_run("Failed to start", 1)

    def _poll_run(self) -> None:
        if self.proc is None:
            return
        log = self.query_one("#log-stream", RichLog)
        should_scroll = self._log_tail.should_follow(log)
        if self.show_log:
            try:
                previous_offset = self.log_offset
                with self.log_file.open("rb") as stream:
                    stream.seek(self.log_offset)
                    for line in stream:
                        if not line.endswith(b"\n") and self.proc.returncode is None:
                            break
                        self.log_offset += len(line)
                        log.write(
                            line.decode(errors="replace").rstrip("\r\n"),
                            scroll_end=False,
                        )
                if self.log_offset != previous_offset:
                    self._log_tail.scroll_if_following(self, log, should_scroll)
            except OSError:
                pass

        try:
            summary = self.summary_file.read_text(encoding="utf-8")
        except OSError:
            summary = ""
        if summary and summary != self.summary_text:
            summary_scroll = self.query_one("#summary-scroll", VerticalScroll)
            follow_summary = self._summary_tail.should_follow(summary_scroll)
            self.summary_text = summary
            self.query_one("#summary-content", Static).update(summary)
            self._summary_tail.scroll_if_following(self, summary_scroll, follow_summary)

        if self.proc.returncode is not None and not self.stopping:
            if not self.summary_text:
                try:
                    self.summary_text = self.log_file.read_text(
                        encoding="utf-8", errors="replace"
                    ).strip()
                except OSError:
                    pass
                if self.summary_text:
                    summary_scroll = self.query_one("#summary-scroll", VerticalScroll)
                    follow_summary = self._summary_tail.should_follow(summary_scroll)
                    self.query_one("#summary-content", Static).update(self.summary_text)
                    self._summary_tail.scroll_if_following(
                        self, summary_scroll, follow_summary
                    )
            status = (
                "Paused"
                if self.summary_text.startswith("Status: Paused\n")
                else "Finished"
            )
            self._finish_run(status, self.proc.returncode)
        elif not self.stopping and self.run_started_at:
            elapsed = int(time.monotonic() - self.run_started_at)
            mode_label = "verbose" if self.show_log else "silent"
            pause_suffix = (
                " — pausing after current download..." if self.pause_requested else ""
            )
            self.query_one("#run-status", Static).update(
                f"Running twitter_posts_auto.py ({mode_label}) — {elapsed}s elapsed{pause_suffix}"
            )

    def _finish_run(self, status: str, code: int) -> None:
        self.proc = None
        self.exit_code = code
        elapsed_suffix = (
            f" ({int(time.monotonic() - self.run_started_at)}s)"
            if self.run_started_at
            else ""
        )
        self.query_one("#run-status", Static).update(
            f"{status} twitter_posts_auto.py — exit code {code}{elapsed_suffix}"
        )
        self.query_one("#pause", Button).disabled = True
        self.query_one("#stop", Button).disabled = True
        self.query_one("#new-run", Button).disabled = False

    def action_pause_run(self) -> None:
        pause = self.query_one("#pause", Button)
        if self.proc is None or self.proc.returncode is not None or pause.disabled:
            return
        try:
            self.pause_file.touch()
        except OSError as err:
            self.notify(str(err), severity="error")
            return
        self.pause_requested = True
        pause.disabled = True
        self.query_one("#run-status", Static).update(
            "Pause requested — finishing the current download..."
        )

    async def _stop_process(self) -> None:
        proc = self.proc
        if proc is None:
            return
        pgid = proc.pid
        ig_auto.IgAutoApp._signal_pgid(pgid, signal.SIGTERM)
        for _ in range(40):
            if not ig_auto.IgAutoApp._pgid_alive(pgid):
                return
            await asyncio.sleep(0.1)
        ig_auto.IgAutoApp._signal_pgid(pgid, signal.SIGKILL)
        await proc.wait()

    async def action_stop_run(self) -> None:
        if self.proc is None or self.stopping:
            return
        self.stopping = True
        self.query_one("#pause", Button).disabled = True
        self.query_one("#stop", Button).disabled = True
        self.query_one("#run-status", Static).update("Stopping the X downloader…")
        await self._stop_process()
        self._poll_run()
        self._finish_run("Stopped", 130)

    def action_new_run(self) -> None:
        if self.proc is None:
            self.query_one("#run-view").add_class("hidden")
            self.query_one("#setup-view").remove_class("hidden")
            self.query_one("#fresh-cb", Checkbox).value = False
            self._validate_setup()
            self.query_one("#url-input", Input).focus()

    async def action_quit_app(self) -> None:
        self.stopping = True
        await self._stop_process()
        self.exit(self.exit_code)

    async def on_unmount(self) -> None:
        await self._stop_process()

    def _copy(self, summary: bool) -> None:
        label = "summary" if summary else "log"
        if summary:
            text = self.summary_text
        else:
            text = (
                self.log_file.read_text(encoding="utf-8", errors="replace")
                if self.log_file.is_file()
                else ""
            )
        if text.strip():
            self.copy_to_clipboard(text)
            ig_auto.copy_text_to_system_clipboard(text)
            line_count = len(text.splitlines())
            self.notify(f"Copied {label} to clipboard ({line_count} lines).", timeout=3)
        else:
            self.notify(
                f"No {label} content to copy yet.", severity="warning", timeout=3
            )

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        match event.button.id:
            case "start":
                await self._start_run()
            case "pause":
                self.action_pause_run()
            case "stop":
                await self.action_stop_run()
            case "new-run":
                self.action_new_run()
            case "setup-quit" | "run-quit":
                await self.action_quit_app()
            case "copy-log" | "copy-summary":
                self._copy(event.button.id == "copy-summary")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_reload_argument(parser)
    parser.add_argument("--url", default="", help="initial X URL")
    parser.add_argument("--max-posts", type=int, help="initial post limit")
    parser.add_argument("--limit", type=int, help="initial media file limit")
    parser.add_argument(
        "--thread",
        action="store_true",
        help="pre-check Follow self-thread for a direct post URL",
    )
    twitter_posts_auto.add_media_arguments(parser)
    twitter_posts_auto.add_pacing_arguments(parser)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--launch-browser",
        action="store_true",
        help="open the configured Chrome profile and exit when its last window closes",
    )
    modes.add_argument(
        "--login", action="store_true", help="check X sign-in in Chrome and exit"
    )
    args = parser.parse_args(argv)
    if args.launch_browser:
        return launch_browser(
            "x", ig_auto.DEFAULT_ENV_FILE, reload_extension=args.reload_chrome_extension
        )
    if args.login:
        return launch_login_check(
            "x", ig_auto.DEFAULT_ENV_FILE, reload_extension=args.reload_chrome_extension
        )
    settings = ig_auto.load_dotenv_dict(ig_auto.DEFAULT_ENV_FILE) | os.environ
    try:
        pacing = twitter_posts_auto.DownloadPacing.from_env(settings, args)
    except ValueError as err:
        parser.error(str(err))
    with TemporaryDirectory(prefix="twitter-auto-") as run_dir:
        app = TwitterAutoApp(
            twitter_posts_auto.SCRIPT_DIR,
            pause_file=Path(run_dir) / "pause",
            initial_url=args.url,
            reload_extension=args.reload_chrome_extension,
            max_posts=args.max_posts,
            limit=args.limit,
            scan_source=args.scan_source,
            media_type=args.media_type,
            scan_mode=args.scan_mode,
            follow_thread=args.thread,
            pacing=pacing,
        )
        return int(app.run() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
