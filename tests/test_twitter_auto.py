import asyncio
import sys
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Button, Checkbox, Input, RichLog

from chrome_extension_media_downloader import twitter_auto, twitter_posts_auto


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
