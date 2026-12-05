import asyncio
import json
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Button, Checkbox, Collapsible, Input, RichLog, Static

from chrome_extension_media_downloader import twitter_auto, twitter_posts_auto


def test_x_launcher_shows_resume_and_start_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader, "DEFAULT_STATE_DIR", tmp_path
    )
    path = twitter_posts_auto.checkpoint_path("NASA")
    path.write_text(
        json.dumps({"posts": {"100": None, "101": ["1"]}}), encoding="utf-8"
    )
    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url="https://x.com/NASA")

    async def scenario() -> None:
        async with app.run_test(size=(100, 40)) as pilot:
            start = app.query_one("#start", Button)
            fresh = app.query_one("#fresh-cb", Checkbox)
            info = app.query_one("#checkpoint-info", Static)
            url = app.query_one("#url-input", Input)
            assert not fresh.value
            assert str(start.label) == "Resume"
            assert "1 completed · 1 partial" in str(info.render())
            assert "--fresh" not in app._read_setup()[1]

            await pilot.click("#fresh-cb")
            assert fresh.value
            assert str(start.label) == "Start fresh"
            assert "--fresh" in app._read_setup()[1]
            assert "backed up" in str(info.render())

            app.action_new_run()
            assert not fresh.value
            assert str(start.label) == "Resume"

            url.value = "https://x.com/another"
            await pilot.pause()
            assert str(start.label) == "Start"
            assert not app.query_one("#checkpoint-controls").has_class("hidden")

            url.value = "https://x.com/NASA/status/100"
            await pilot.pause()
            assert app.query_one("#checkpoint-controls").has_class("hidden")
            assert "--fresh" not in app._read_setup()[1]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "old_progress", ['{"posts": {"100": null, "101": ["1"]}}', "malformed"]
)
def test_x_start_fresh_archives_previous_checkpoint(
    old_progress: str, tmp_path: Path
) -> None:
    path = twitter_posts_auto.checkpoint_path("NASA", tmp_path)
    path.write_text(old_progress, encoding="utf-8")

    with twitter_posts_auto.profile_checkpoint(
        tmp_path, "NASA", fresh=True
    ) as checkpoint:
        assert checkpoint.posts == {}
        assert twitter_posts_auto.read_checkpoint(path) == {}
        assert [
            backup.read_text(encoding="utf-8")
            for backup in tmp_path.glob("x_photos_nasa.before-fresh-*.json")
        ] == [old_progress]
        checkpoint.posts["102"] = None
        checkpoint.save()

    with twitter_posts_auto.profile_checkpoint(tmp_path, "nasa") as checkpoint:
        assert checkpoint.posts == {"102": None}


def test_x_pacing_controls_validate_and_pass_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url="https://x.com/NASA")

    async def scenario() -> None:
        async with app.run_test(size=(100, 44)) as pilot:
            assert app.query_one("#pacing", Collapsible).collapsed
            batch_size = app.query_one("#batch-size", Input)
            assert batch_size.value == "5"
            batch_size.value = "3"
            photo_max = app.query_one("#item-delay-max", Input)
            photo_max.value = "4"
            await pilot.pause()
            assert app.query_one("#start", Button).disabled

            app.query_one("#item-delay-min", Input).value = "0"
            app.query_one("#delay-min", Input).value = "2"
            app.query_one("#delay-max", Input).value = "2"
            await pilot.pause()
            assert not app.query_one("#start", Button).disabled
            assert app._read_setup()[1] == [
                "--single-tab",
                "--batch-size",
                "3",
                "--item-delay-min",
                "0",
                "--item-delay-max",
                "4",
                "--delay-min",
                "2",
                "--delay-max",
                "2",
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("pause_at_batch", "max_posts", "expected_next_batch"),
    [(False, None, True), (True, None, False), (False, 2, False)],
)
def test_x_pacing_between_photos_and_batches(
    pause_at_batch: bool,
    max_posts: int | None,
    expected_next_batch: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    events = []
    paused = False
    profile = "https://x.com/NASA"
    posts = [f"{profile}/status/{post_id}" for post_id in range(100, 104)]
    checkpoint = twitter_posts_auto.Checkpoint(tmp_path / "state.json", {"101": None})

    def photos(_page, target, _timeout):
        count = 2 if target.url == posts[0] else 1
        return [f"{target.url}/photo/{index + 1}" for index in range(count)]

    def download(_page, url, _timeout):
        events.append(url)
        return "Saved photo.jpg."

    def wait(seconds, stop_check=None):
        nonlocal paused
        events.append(seconds)
        if pause_at_batch and seconds == 120:
            paused = True
        return stop_check()

    monkeypatch.setattr(twitter_posts_auto, "open_target", lambda *_args: None)
    monkeypatch.setattr(twitter_posts_auto, "post_photos", photos)
    monkeypatch.setattr(twitter_posts_auto, "open_photo", lambda *_args: None)
    monkeypatch.setattr(twitter_posts_auto, "download_photo", download)
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader, "sleep_interruptible", wait
    )
    args = Namespace(
        pacing=twitter_posts_auto.DownloadPacing(2, 7, 7, 2, 2),
        timeout=5,
        login_timeout=5,
        limit=None,
        max_posts=max_posts,
        setup_only=False,
        webhook_url=None,
    )
    progress = twitter_posts_auto.RunProgress(profile, tmp_path / "summary.txt")
    targets = (twitter_posts_auto.PostTarget(post, True) for post in posts)

    assert (
        twitter_posts_auto.download_posts(
            None,
            targets,
            args,
            lambda: paused,
            checkpoint=checkpoint,
            progress=progress,
        )
        == 0
    )

    expected = [
        f"{posts[0]}/photo/1",
        7,
        f"{posts[0]}/photo/2",
        7,
        f"{posts[2]}/photo/1",
    ]
    if max_posts is None:
        expected.append(120)
    if expected_next_batch:
        expected.append(f"{posts[3]}/photo/1")
    assert events == expected
    assert progress.skipped == 1
    if pause_at_batch:
        assert "103" not in checkpoint.posts
        assert progress.path.read_text(encoding="utf-8").startswith("Status: Paused\n")


@pytest.mark.parametrize("load_after", [1, 8])
def test_x_grid_waits_for_late_tiles(load_after: int) -> None:
    page = MagicMock()
    page.evaluate.return_value = 0
    seconds_waited = 0
    first = "https://x.com/NASA/status/101"
    second = "https://x.com/NASA/status/100"

    def wait(milliseconds: int) -> None:
        nonlocal seconds_waited
        assert milliseconds == 1000
        seconds_waited += 1

    def tile_links(_expression: str) -> list[str]:
        urls = [f"{first}/photo/1"]
        if seconds_waited >= load_after:
            urls.append(f"{second}/photo/1")
        return urls

    page.wait_for_timeout.side_effect = wait
    page.locator.return_value.evaluate_all.side_effect = tile_links

    posts = list(twitter_posts_auto.grid_posts(page, "NASA", 5, lambda: False))

    assert [post.url for post in posts] == [first, second]
    assert seconds_waited == load_after + 40


def test_x_reposts_are_opt_in_in_the_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url="https://x.com/NASA")

    async def scenario() -> None:
        async with app.run_test(size=(100, 36)) as pilot:
            reposts = app.query_one("#include-reposts", Checkbox)
            assert not reposts.value and not reposts.disabled
            assert "--include-reposts" not in app._read_setup()[1]
            await pilot.click("#include-reposts")
            assert reposts.value
            assert "--include-reposts" in app._read_setup()[1]

            app.query_one("#url-input", Input).value = "https://x.com/NASA/status/101"
            await pilot.pause()
            assert reposts.disabled
            assert "--include-reposts" not in app._read_setup()[1]

    asyncio.run(scenario())


def test_x_timeline_selects_marked_reposts_and_own_photos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = MagicMock()
    rows = [
        ("101", ["https://x.com/NASA/status/101/photo/1"], None),
        ("102", ["https://x.com/Other/status/102/photo/1"], "https://x.com/nasa"),
        ("102", ["https://x.com/Other/status/102/photo/2"], "https://x.com/nasa"),
        ("103", ["https://x.com/Other/status/103/photo/1"], None),
        ("104", ["https://x.com/Other/status/104/photo/1"], "https://x.com/Someone"),
        ("105", ["https://x.com/Other/status/105/photo/1"], ""),
        ("106", ["https://x.com/Other/status/107/photo/1"], "https://x.com/nasa"),
    ]
    page.locator.return_value.evaluate_all.return_value = rows
    monkeypatch.setattr(
        twitter_posts_auto,
        "scroll_batches",
        lambda _page, read, _pause: iter((read(),)),
    )

    assert [
        post.url
        for post in twitter_posts_auto.timeline_posts(page, "NASA", 5, lambda: False)
    ] == [
        "https://x.com/NASA/status/101",
        "https://x.com/Other/status/102",
        "https://x.com/Other/status/105",
    ]


@pytest.mark.parametrize("include_reposts", [False, True])
def test_x_profile_scan_keeps_grid_posts_with_reposts_enabled(
    include_reposts: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = twitter_posts_auto.PostTarget("https://x.com/NASA/status/101", True)
    older = twitter_posts_auto.PostTarget("https://x.com/NASA/status/100", True)
    repost = twitter_posts_auto.PostTarget("https://x.com/Other/status/102", True)
    timeline = MagicMock(side_effect=lambda *_args: iter((repost, own)))
    monkeypatch.setattr(twitter_posts_auto, "timeline_posts", timeline)
    monkeypatch.setattr(
        twitter_posts_auto, "grid_posts", lambda *_args: iter((own, older))
    )
    open_target = MagicMock()
    monkeypatch.setattr(twitter_posts_auto, "open_target", open_target)
    grid_url = "https://x.com/NASA/media?filter=photo"
    args = Namespace(
        include_reposts=include_reposts, url=grid_url, timeout=5, login_timeout=5
    )

    posts = list(
        twitter_posts_auto.profile_posts(
            MagicMock(),
            "NASA",
            args,
            lambda: False,
            twitter_posts_auto.RunProgress(grid_url),
        )
    )

    assert posts == ([repost, own, older] if include_reposts else [own, older])
    assert timeline.call_count == int(include_reposts)
    assert [call.args[1] for call in open_target.call_args_list] == (
        ["https://x.com/NASA", grid_url] if include_reposts else [grid_url]
    )


def test_x_launcher_updates_live_panes_and_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    app = twitter_auto.TwitterAutoApp(
        tmp_path, initial_url="https://x.com/NASA", max_posts=3
    )
    worker_command = app._command

    def command(url: str, flags: list[str]) -> list[str]:
        assert url == "https://x.com/NASA/media?filter=photo"
        assert flags == ["--max-posts", "3", "--single-tab"]
        assert (
            Path(worker_command(url, flags)[2])
            == Path(twitter_posts_auto.__file__).resolve()
        )
        return [
            sys.executable,
            "-c",
            """
import sys
import time
from pathlib import Path

summary, pause = map(Path, sys.argv[1:])
print("Starting test download", flush=True)
summary.write_text("Status: Running\\nPhotos saved: 1\\n", encoding="utf-8")
while not pause.exists():
    time.sleep(0.025)
summary.write_text("Status: Paused\\nPhotos saved: 2\\n", encoding="utf-8")
print("Paused test download", flush=True)
""",
            str(app.summary_file),
            str(app.pause_file),
        ]

    monkeypatch.setattr(app, "_command", command)

    async def scenario() -> None:
        async with app.run_test(size=(100, 36)) as pilot:
            await pilot.click("#start")
            async with asyncio.timeout(5):
                while "Photos saved: 1" not in app.summary_text:
                    await asyncio.sleep(0.05)
            assert not app.query_one("#log-pane").has_class("hidden")
            assert app.query_one("#log-stream", RichLog).lines
            assert not app.query_one("#pause", Button).disabled

            await pilot.press("p")
            async with asyncio.timeout(5):
                while app.proc is not None:
                    await asyncio.sleep(0.05)
            assert app.pause_file.exists()
            assert app.summary_text == "Status: Paused\nPhotos saved: 2\n"
            assert not app.query_one("#new-run", Button).disabled

            await pilot.click("#new-run")
            app.query_one("#show-log", Checkbox).value = False
            await pilot.click("#start")
            async with asyncio.timeout(5):
                while "Photos saved: 1" not in app.summary_text:
                    await asyncio.sleep(0.05)
            assert app.query_one("#log-pane").has_class("hidden")
            assert not app.pause_file.exists()
            await pilot.press("s")
            assert app.proc is None

    asyncio.run(scenario())


def test_x_live_tail_respects_manual_scroll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url="https://x.com/NASA")

    async def scenario() -> None:
        async with app.run_test(size=(120, 24)) as pilot:
            app.query_one("#setup-view").add_class("hidden")
            app.query_one("#run-view").remove_class("hidden")
            app.proc = MagicMock(returncode=None)
            log = app.query_one("#log-stream", RichLog)
            summary = app.query_one("#summary-scroll", VerticalScroll)

            async def add_lines(start: int, end: int) -> None:
                with app.log_file.open("a", encoding="utf-8") as output:
                    output.writelines(
                        f"Log line {index}\n" for index in range(start, end)
                    )
                app.summary_file.write_text(
                    "".join(f"Summary line {index}\n" for index in range(end)),
                    encoding="utf-8",
                )
                app._poll_run()
                await pilot.pause()
                await pilot.pause()

            try:
                await add_lines(0, 50)
                assert log.max_scroll_y > 0 and summary.max_scroll_y > 0
                assert all(
                    twitter_auto.ig_auto.is_at_scroll_end(pane)
                    for pane in (log, summary)
                )

                log.scroll_home(animate=False)
                summary.scroll_home(animate=False)
                await pilot.pause()
                await add_lines(50, 65)
                assert log.scroll_y == summary.scroll_y == 0

                log.scroll_end(animate=False)
                summary.scroll_end(animate=False)
                await pilot.pause()
                await add_lines(65, 80)
                assert all(
                    twitter_auto.ig_auto.is_at_scroll_end(pane)
                    for pane in (log, summary)
                )
            finally:
                app.proc = None

    asyncio.run(scenario())


def test_x_worker_summary_reports_latest_progress(tmp_path: Path) -> None:
    path = tmp_path / "summary.txt"
    progress = twitter_posts_auto.RunProgress("https://x.com/NASA", path)
    progress.update("Starting")
    assert path.read_text(encoding="utf-8").startswith("Status: Starting\n")

    progress.record("Saved first.jpg.")
    progress.saved = 2
    progress.attempted = 1
    progress.skipped = 3
    progress.record("Saved second.jpg.")
    progress.update("Paused", progress.counts())
    text = path.read_text(encoding="utf-8")
    assert text.startswith("Status: Paused\n")
    assert "Photos saved: 2\nPosts attempted: 1\nCompleted posts skipped: 3\n" in text
    assert progress.counts() in text
    assert "Saved first.jpg.\nSaved second.jpg.\n" in text
