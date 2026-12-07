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
    #run-status { height: auto; background: $boost; padding: 0 1; }
    #panes { height: 1fr; }
    .pane { height: 1fr; width: 1fr; border: round $primary; }
    #log-pane { margin-right: 1; }
    .pane Button { height: 1; border: none; min-width: 18; dock: top; }
    #log-stream, #summary-scroll { height: 1fr; padding: 0 1; }
    .hidden { display: none; }
    """

    def __init__(
        self,
        output_dir: Path,
        *,
        initial_url: str = "",
        reload_extension: bool = False,
        max_posts: int | None = None,
        limit: int | None = None,
        scan_source: str = "posts",
        media_type: str = "both",
        scan_mode: str = "as-you-go",
        pacing: twitter_posts_auto.DownloadPacing = twitter_posts_auto.DEFAULT_PACING,
    ) -> None:
        super().__init__()
        self.reload_extension = reload_extension
        self.settings = ig_auto.load_dotenv_dict(ig_auto.DEFAULT_ENV_FILE) | os.environ
        self.initial_url = initial_url or self.settings.get("X_URL", "")
        self.initial_max_posts = str(max_posts) if max_posts is not None else ""
        self.initial_limit = str(limit) if limit is not None else ""
        self.initial_scan_source = scan_source
        self.initial_media_type = media_type
        self.initial_scan_mode = scan_mode
        self.initial_pacing = pacing
        self.log_file = output_dir / "twitter_posts_auto.log"
        self.summary_file = output_dir / "twitter_posts_auto_summary.txt"
        self.pause_file = output_dir / "pause"
        self.proc: asyncio.subprocess.Process | None = None
        self.log_offset = 0
        self.summary_text = ""
        self.show_log = True
        self.stopping = False
        self.exit_code = 0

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
            yield Label("X profile, post, photo, or video URL")
            yield Input(
                self.initial_url, placeholder="https://x.com/HANDLE", id="url-input"
            )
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
                    yield Button("Copy Log to Clipboard", id="copy-log")
                    yield RichLog(
                        id="log-stream", max_lines=2000, wrap=True, auto_scroll=False
                    )
                with Vertical(id="summary-pane", classes="pane"):
                    yield Button("Copy Summary to Clipboard", id="copy-summary")
                    with VerticalScroll(id="summary-scroll"):
                        yield Static(
                            "Waiting for summary…", id="summary-content", markup=False
                        )
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#log-pane").border_title = "Live Log"
        self.query_one("#summary-pane").border_title = "Live Summary"
        self.query_one("#url-input", Input).focus()
        self._validate_setup()
        self.set_interval(0.25, self._poll_run)

    def _read_setup(self) -> tuple[str, list[str]]:
        raw_url = self.query_one("#url-input", Input).value.strip()
        if not raw_url:
            raise ValueError("Enter an X profile, post, photo, or video URL.")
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
        if twitter_posts_auto.PROFILE_PATH.fullmatch(urlsplit(url).path):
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
            if pacing_values[name] != default:
                flags.extend((f"--{option}", str(pacing_values[name])))
        twitter_posts_auto.DownloadPacing(**pacing_values)
        return url, flags

    def _validate_setup(self) -> None:
        try:
            url, _ = self._read_setup()
        except ValueError as err:
            message = str(err)
            profile = None
        else:
            message = ""
            profile = twitter_posts_auto.PROFILE_PATH.fullmatch(urlsplit(url).path)
        self.query_one("#validation", Static).update(message)
        source = self.query_one("#scan-source", Select)
        source.disabled = profile is None
        self.query_one("#scan-mode").disabled = profile is None
        self.query_one("#include-reposts", Checkbox).disabled = (
            profile is None or source.value == "media"
        )
        can_start = self._refresh_checkpoint_controls(profile[1] if profile else None)
        self.query_one("#start", Button).disabled = bool(message) or not can_start

    def _refresh_checkpoint_controls(self, handle: str | None) -> bool:
        self.query_one("#checkpoint-controls").set_class(handle is None, "hidden")
        start = self.query_one("#start", Button)
        if handle is None:
            start.label = "Start"
            return True

        fresh = self.query_one("#fresh-cb", Checkbox).value
        info = self.query_one("#checkpoint-info", Static)
        path = twitter_posts_auto.checkpoint_path(handle)
        try:
            checkpoint = twitter_posts_auto.read_checkpoint(path)
        except (OSError, RuntimeError):
            info.update(
                "Saved progress could not be read. Select Start fresh to back it up and start over."
            )
            start.label = "Start fresh" if fresh else "Resume"
            return fresh

        if checkpoint is None:
            info.update("No saved progress yet.")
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
            info.update(
                f"Account history ({media_type}) · {completed} completed · {len(ids) - completed} to check"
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
        return [
            "uv",
            "run",
            str(Path(twitter_posts_auto.__file__).resolve()),
            "--url",
            url,
            "--summary-file",
            str(self.summary_file),
            "--pause-file",
            str(self.pause_file),
            *flags,
        ]

    async def _start_run(self) -> None:
        if self.proc is not None or self.query_one("#start", Button).disabled:
            return
        url, flags = self._read_setup()
        self.show_log = self.query_one("#show-log", Checkbox).value
        self.log_offset = 0
        self.summary_text = ""
        self.stopping = False
        is_profile = (
            twitter_posts_auto.PROFILE_PATH.fullmatch(urlsplit(url).path) is not None
        )

        self.query_one("#setup-view").add_class("hidden")
        self.query_one("#run-view").remove_class("hidden")
        self.query_one("#log-pane").set_class(not self.show_log, "hidden")
        self.query_one("#log-stream", RichLog).clear()
        self.query_one("#summary-scroll", VerticalScroll).scroll_home(animate=False)
        self.query_one("#summary-content", Static).update("Waiting for summary…")
        self.query_one("#run-status", Static).update(f"Running {url}")
        self.query_one("#pause", Button).set_class(not is_profile, "hidden")
        self.query_one("#pause", Button).disabled = not is_profile
        self.query_one("#stop", Button).disabled = False
        self.query_one("#new-run", Button).disabled = True
        try:
            self.pause_file.unlink(missing_ok=True)
            self.summary_file.unlink(missing_ok=True)
            with self.log_file.open("wb") as log:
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
        should_scroll = ig_auto.is_at_scroll_end(log)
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
                if should_scroll and self.log_offset != previous_offset:
                    self.call_after_refresh(log.scroll_end, animate=False)
            except OSError:
                pass

        try:
            summary = self.summary_file.read_text(encoding="utf-8")
        except OSError:
            summary = ""
        if summary and summary != self.summary_text:
            summary_scroll = self.query_one("#summary-scroll", VerticalScroll)
            follow_summary = ig_auto.is_at_scroll_end(summary_scroll)
            self.summary_text = summary
            self.query_one("#summary-content", Static).update(summary)
            if follow_summary:
                self.call_after_refresh(summary_scroll.scroll_end, animate=False)

        if self.proc.returncode is not None and not self.stopping:
            if not self.summary_text:
                try:
                    self.summary_text = self.log_file.read_text(
                        encoding="utf-8", errors="replace"
                    ).strip()
                except OSError:
                    pass
                if self.summary_text:
                    self.query_one("#summary-content", Static).update(self.summary_text)
            status = (
                "Paused"
                if self.summary_text.startswith("Status: Paused\n")
                else "Finished"
            )
            self._finish_run(status, self.proc.returncode)

    def _finish_run(self, status: str, code: int) -> None:
        self.proc = None
        self.exit_code = code
        self.query_one("#run-status", Static).update(f"{status} · exit code {code}")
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
        pause.disabled = True
        self.query_one("#run-status", Static).update(
            "Pause requested · finishing the current download"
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
        if summary:
            text = self.summary_text
        else:
            text = (
                self.log_file.read_text(encoding="utf-8", errors="replace")
                if self.log_file.is_file()
                else ""
            )
        if text:
            self.copy_to_clipboard(text)
            ig_auto.copy_text_to_system_clipboard(text)
            self.notify("Copied to clipboard.")
        else:
            self.notify("No output to copy yet.", severity="warning")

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
    try:
        pacing = twitter_posts_auto.DownloadPacing.from_args(args)
    except ValueError as err:
        parser.error(str(err))
    with TemporaryDirectory(prefix="twitter-auto-") as output_dir:
        app = TwitterAutoApp(
            Path(output_dir),
            initial_url=args.url,
            reload_extension=args.reload_chrome_extension,
            max_posts=args.max_posts,
            limit=args.limit,
            scan_source=args.scan_source,
            media_type=args.media_type,
            scan_mode=args.scan_mode,
            pacing=pacing,
        )
        return int(app.run() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
