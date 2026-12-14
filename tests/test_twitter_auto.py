import asyncio
import json
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from textual.containers import VerticalScroll
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    Input,
    RichLog,
    Select,
    Static,
)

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
            assert "0 completed · 2 to check" in str(info.render())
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
        assert twitter_posts_auto.read_checkpoint(path) == checkpoint
        assert [
            backup.read_text(encoding="utf-8")
            for backup in tmp_path.glob("x_posts_nasa.before-fresh-*.json")
        ] == [old_progress]
        checkpoint.media["102"] = None
        checkpoint.save()

    with twitter_posts_auto.profile_checkpoint(tmp_path, "nasa") as checkpoint:
        assert checkpoint.media == {"102": None}


def test_x_legacy_photos_checkpoint_migrates_and_backs_up_on_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader, "DEFAULT_STATE_DIR", tmp_path
    )
    legacy = tmp_path / "x_photos_nasa.json"
    canonical = twitter_posts_auto.checkpoint_path("NASA", tmp_path)
    assert canonical.name == "x_posts_nasa.json"
    legacy_payload = json.dumps({"posts": {}, "media": {"100": None}})
    legacy.write_text(legacy_payload, encoding="utf-8")

    # Launcher sees legacy x_photos_<handle>.json progress as Resume.
    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url="https://x.com/NASA")

    async def check_banner() -> None:
        async with app.run_test(size=(100, 40)):
            assert str(app.query_one("#start", Button).label) == "Resume"

    asyncio.run(check_banner())

    # Resume reads legacy file and saves into canonical x_posts_<handle>.json.
    with twitter_posts_auto.profile_checkpoint(tmp_path, "NASA") as checkpoint:
        assert checkpoint.path == canonical
        assert checkpoint.media == {"100": None}
        checkpoint.media["101"] = None
        checkpoint.save()
    assert canonical.is_file()

    # Fresh run on a profile with only a legacy checkpoint backs up legacy and creates canonical empty file.
    canonical.unlink()
    with twitter_posts_auto.profile_checkpoint(
        tmp_path, "NASA", fresh=True
    ) as checkpoint:
        assert checkpoint.media == {}
        assert canonical.is_file()
        assert [
            backup.read_text(encoding="utf-8")
            for backup in tmp_path.glob("x_posts_nasa.before-fresh-*.json")
        ] == [legacy_payload]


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
def test_x_pacing_between_downloads_and_batches(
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
    checkpoint = twitter_posts_auto.Checkpoint(
        tmp_path / "state.json", {}, {"101": None}
    )

    page = MagicMock(url=profile)

    def open_target(_page, url, *_args):
        page.url = url

    def inventory(_button, post, _timeout):
        kinds = ("photo", "video") if post == posts[0] else ("photo",)
        return [
            twitter_posts_auto.Attachment(index, kind, f"{post}/{kind}/{index + 1}")
            for index, kind in enumerate(kinds)
        ]

    def download(_page, _button, _timeout):
        url = page.url
        events.append(url)
        if url == posts[0]:
            return twitter_posts_auto.DownloadResult(1, 2, "Only 1 of 2 files saved.")
        return twitter_posts_auto.DownloadResult(1, 1, "Saved file.")

    def wait(seconds, stop_check=None):
        nonlocal paused
        events.append(seconds)
        if pause_at_batch and seconds == 120:
            paused = True
        return stop_check()

    article = MagicMock()
    article.evaluate_all.return_value = [[None, [], None, None, []]]
    monkeypatch.setattr(twitter_posts_auto, "open_target", open_target)
    monkeypatch.setattr(
        twitter_posts_auto, "post_article", MagicMock(return_value=article)
    )
    monkeypatch.setattr(twitter_posts_auto, "resolved_attachments", inventory)
    monkeypatch.setattr(twitter_posts_auto, "click_download", download)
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
    targets = (twitter_posts_auto.PostTarget(post) for post in posts)

    assert (
        twitter_posts_auto.download_posts(
            page,
            targets,
            args,
            lambda: paused,
            checkpoint=checkpoint,
            progress=progress,
        )
        == 0
    )

    expected = [
        posts[0],
        7,
        f"{posts[0]}/photo/1",
        7,
        f"{posts[0]}/video/2",
        7,
        posts[2],
    ]
    if max_posts is None:
        expected.append(120)
    if expected_next_batch:
        expected.append(posts[3])
    assert events == expected
    assert progress.skipped == 1
    assert checkpoint.media["100"] is None
    assert progress.failures == 0
    assert progress.saved == (5 if expected_next_batch else 4)
    if pause_at_batch:
        assert "103" not in checkpoint.media
        assert progress.path.read_text(encoding="utf-8").startswith("Status: Paused\n")


@pytest.mark.parametrize("load_after", [1, 8])
def test_x_posts_wait_for_late_media(load_after: int) -> None:
    page = MagicMock()
    page.evaluate.return_value = 0
    seconds_waited = 0
    first = "https://x.com/NASA/status/101"
    second = "https://x.com/NASA/status/100"

    def wait(milliseconds: int) -> None:
        nonlocal seconds_waited
        assert milliseconds == 1000
        seconds_waited += 1

    def timeline_rows(_expression: str, _selector: str) -> list:
        photo = f"{first}/photo/1"
        video = f"{second}/video/1"
        rows = [("101", [photo], None, photo, ["photo"])]
        if seconds_waited >= load_after:
            rows.append(("100", [video], None, video, ["video"]))
        return rows

    page.wait_for_timeout.side_effect = wait
    page.locator.return_value.evaluate_all.side_effect = timeline_rows

    posts = list(twitter_posts_auto.timeline_posts(page, "NASA", 5, lambda: False))

    assert [post.url for post in posts] == [first, second]
    assert seconds_waited == load_after + 40


def test_x_waits_for_known_media_on_permalink(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = twitter_posts_auto
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    post = "https://x.com/demo/status/101"
    photo = worker.Attachment(0, "photo", f"{post}/photo/1")
    video = worker.Attachment(1, "video", f"{post}/video/2")
    target = worker.PostTarget(post, (photo.url, video.url), kinds=("photo", "video"))
    page = MagicMock()
    article = MagicMock()
    article.locator.return_value.first.is_visible.return_value = True
    find_article = MagicMock(side_effect=[None, article, article])
    resolve = MagicMock(side_effect=[[photo], [photo, video]])
    monkeypatch.setattr(worker, "post_article", find_article)
    monkeypatch.setattr(worker, "open_target", MagicMock())
    monkeypatch.setattr(worker, "resolved_attachments", resolve)

    def download(*args):
        assert find_article.call_count == 3
        assert resolve.call_count == 2
        return worker.DownloadResult(2, 2, "Saved 2 of 2 files.")

    monkeypatch.setattr(worker, "click_download", download)
    progress = worker.RunProgress(post)
    args = Namespace(timeout=1, login_timeout=0, limit=None)
    worker.download_post(
        page, target, args, progress, None, lambda: False, attachment=None
    )
    assert page.wait_for_timeout.call_count == 2
    assert progress.saved == 2


def test_x_resume_keeps_legacy_photos_and_saved_video(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    checkpoint = worker.Checkpoint(tmp_path / "state.json", {"101": None}, {"101": [1]})
    batch = MagicMock(return_value=worker.DownloadResult(1, 1, "Saved new-video.mp4."))
    navigation = MagicMock()
    article = MagicMock()
    article.evaluate_all.return_value = [[None, [], None, None, []]]
    post = "https://x.com/NASA/status/101"
    kinds = ("photo", "video", "video")
    inventory = [
        worker.Attachment(index, kind, f"{post}/{kind}/{index + 1}")
        for index, kind in enumerate(kinds)
    ]
    monkeypatch.setattr(worker, "open_target", navigation)
    monkeypatch.setattr(worker, "post_article", MagicMock(return_value=article))
    monkeypatch.setattr(
        worker, "resolved_attachments", MagicMock(return_value=inventory)
    )
    monkeypatch.setattr(worker, "click_download", batch)
    args = Namespace(timeout=5, login_timeout=5, limit=1)
    progress = worker.RunProgress("https://x.com/NASA")

    worker.download_post(
        MagicMock(),
        worker.PostTarget(post),
        args,
        progress,
        checkpoint,
        lambda: False,
        attachment=None,
    )

    batch.assert_called_once()
    assert [call.args[1] for call in navigation.call_args_list] == [
        post,
        f"{post}/video/3",
    ]
    assert progress.saved == 1
    assert worker.read_checkpoint(checkpoint.path).media == {"101": None}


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

            app.query_one("#scan-source", Select).value = "media"
            app.query_one("#media-type", Select).value = "videos"
            await pilot.pause()
            assert reposts.disabled
            assert app._read_setup()[1] == [
                "--media-type",
                "videos",
                "--scan-source",
                "media",
            ]

            app.query_one("#url-input", Input).value = "https://x.com/NASA/status/101"
            await pilot.pause()
            assert reposts.disabled
            assert "--include-reposts" not in app._read_setup()[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("include_reposts", [False, True])
def test_x_timeline_selects_own_media_and_optional_reposts(
    include_reposts: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = MagicMock()
    rows = [
        ("101", "https://x.com/NASA/status/101/photo/1", None),
        ("102", "https://x.com/Other/status/102/video/1", "https://x.com/nasa"),
        ("102", "https://x.com/Other/status/102/photo/2", "https://x.com/nasa"),
        ("103", "https://x.com/Other/status/103/photo/1", None),
        ("104", "https://x.com/Other/status/104/video/1", "https://x.com/Someone"),
        ("105", "https://x.com/Other/status/105/photo/1", ""),
        ("106", "https://x.com/Other/status/107/photo/1", "https://x.com/nasa"),
        ("108", "https://x.com/NASA/status/108/video/1", None),
    ]
    page.locator.return_value.evaluate_all.return_value = [
        (post_id, [link], reposter, link, [link.split("/")[-2]])
        for post_id, link, reposter in rows
    ]
    monkeypatch.setattr(
        twitter_posts_auto,
        "scroll_batches",
        lambda _page, read, _pause: iter((read(),)),
    )

    posts = list(
        twitter_posts_auto.timeline_posts(
            page, "NASA", 5, lambda: False, include_reposts=include_reposts
        )
    )
    expected = ["https://x.com/NASA/status/101"]
    if include_reposts:
        expected.extend(
            ("https://x.com/Other/status/102", "https://x.com/Other/status/105")
        )
    expected.append("https://x.com/NASA/status/108")
    assert [post.url for post in posts] == expected
    assert posts[-1].attachments == ("https://x.com/NASA/status/108/video/1",)


def test_x_profile_scan_opens_posts_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    own = twitter_posts_auto.PostTarget("https://x.com/NASA/status/101")
    timeline = MagicMock(return_value=iter((own,)))
    monkeypatch.setattr(twitter_posts_auto, "timeline_posts", timeline)
    open_target = MagicMock()
    monkeypatch.setattr(twitter_posts_auto, "open_target", open_target)
    url = twitter_posts_auto.normalize_target("https://x.com/NASA/media?filter=photo")
    args = Namespace(
        scan_source="posts",
        media_type="both",
        include_reposts=True,
        url=url,
        timeout=5,
        login_timeout=5,
    )
    page = MagicMock()

    posts = list(
        twitter_posts_auto.profile_posts(
            page,
            "NASA",
            args,
            lambda: False,
            twitter_posts_auto.RunProgress(url),
        )
    )

    assert posts == [own]
    timeline.assert_called_once()
    assert timeline.call_args.kwargs == {"include_reposts": True, "kind": None}
    open_target.assert_called_once_with(page, "https://x.com/NASA", 5, 5)


@pytest.mark.parametrize(
    ("media_type", "first_pass", "second_pass"),
    [("both", "photo", "video"), ("photos", "photo", None), ("videos", "video", None)],
)
def test_x_media_passes_stream_in_one_tab(
    media_type: str,
    first_pass: str,
    second_pass: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = twitter_posts_auto
    url = "https://x.com/NASA"
    args = Namespace(
        scan_source="media", media_type=media_type, url=url, timeout=5, login_timeout=5
    )
    page = MagicMock()
    photo = worker.PostTarget(f"{url}/status/101", kind="photo")
    video = worker.PostTarget(f"{url}/status/102", kind="video")
    open_target = MagicMock()
    monkeypatch.setattr(worker, "open_target", open_target)
    monkeypatch.setattr(worker, "photo_grid_posts", lambda *_args: iter((photo,)))
    monkeypatch.setattr(
        worker, "timeline_posts", lambda *_args, **_kwargs: iter((video,))
    )
    pause = MagicMock(return_value=False)
    posts = worker.profile_posts(page, "NASA", args, pause, worker.RunProgress(url))

    first = next(posts)
    assert first.kind == first_pass
    first_url = f"{url}/media?filter=photo" if first_pass == "photo" else f"{url}/media"
    open_target.assert_called_once_with(page, first_url, 5, 5)
    if second_pass:
        assert next(posts).kind == second_pass
        assert open_target.call_args.args == (page, f"{url}/media", 5, 5)
    assert list(posts) == []


def test_x_streams_download_before_requesting_more_posts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    url = "https://x.com/NASA/status/101"
    checkpoint = worker.Checkpoint(tmp_path / "state.json", {})
    progress = worker.RunProgress(url, tmp_path / "summary.txt")
    page = MagicMock(url="https://x.com/NASA")
    detail = MagicMock()
    batch = MagicMock(
        side_effect=[
            worker.DownloadResult(1, 1, "Saved photo."),
            worker.DownloadResult(1, 1, "Saved video."),
        ]
    )
    inventory = [
        worker.Attachment(0, "photo", f"{url}/photo/1"),
        worker.Attachment(1, "video", f"{url}/video/2"),
    ]
    monkeypatch.setattr(
        worker, "resolved_attachments", MagicMock(return_value=inventory)
    )
    monkeypatch.setattr(worker, "click_download", batch)
    monkeypatch.setattr(worker, "scan_button", MagicMock())
    navigation = MagicMock()
    monkeypatch.setattr(worker, "open_target", navigation)
    args = Namespace(
        timeout=5,
        login_timeout=5,
        limit=None,
        max_posts=None,
        webhook_url=None,
        setup_only=False,
        pacing=worker.DownloadPacing(5, 0, 0, 0, 0),
    )

    def posts():
        yield worker.PostTarget(url, kind="photo")
        assert worker.read_checkpoint(checkpoint.path).is_complete("101", "photo")
        assert not checkpoint.is_complete("101", "video")
        assert progress.first_saved_post == url
        yield worker.PostTarget(url, kind="video")

    assert (
        worker.download_posts(
            page,
            posts(),
            args,
            lambda: False,
            checkpoint=checkpoint,
            progress=progress,
            detail_tab=lambda: detail,
        )
        == 0
    )
    assert [call.args[:2] for call in navigation.call_args_list] == [
        (detail, f"{url}/photo/1"),
        (detail, f"{url}/video/2"),
    ]
    assert checkpoint.is_complete("101", None)
    assert progress.last_saved_post == url
    assert progress.attempted == 1
    assert progress.saved == 2
    assert f"Last post saved: {url}" in progress.path.read_text()


def test_x_launcher_updates_live_panes_and_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    app = twitter_auto.TwitterAutoApp(
        tmp_path, initial_url="https://x.com/NASA", max_posts=3
    )
    worker_command = app._command

    def command(url: str, flags: list[str]) -> list[str]:
        assert url == "https://x.com/NASA"
        assert flags == ["--max-posts", "3"]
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
summary.write_text("Status: Running\\nMedia files saved: 1\\n", encoding="utf-8")
while not pause.exists():
    time.sleep(0.025)
summary.write_text("Status: Paused\\nMedia files saved: 2\\n", encoding="utf-8")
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
                while "Media files saved: 1" not in app.summary_text:
                    await asyncio.sleep(0.05)
            assert not app.query_one("#log-pane").has_class("hidden")
            assert app.query_one("#log-stream", RichLog).lines
            assert not app.query_one("#pause", Button).disabled

            await pilot.press("p")
            async with asyncio.timeout(5):
                while app.proc is not None:
                    await asyncio.sleep(0.05)
            assert app.pause_file.exists()
            assert app.summary_text == "Status: Paused\nMedia files saved: 2\n"
            assert not app.query_one("#new-run", Button).disabled

            await pilot.click("#new-run")
            app.query_one("#show-log", Checkbox).value = False
            await pilot.click("#start")
            async with asyncio.timeout(5):
                while "Media files saved: 1" not in app.summary_text:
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
    assert (
        "Media files saved: 2\nPosts attempted: 1\nCompleted posts skipped: 3\n" in text
    )
    assert progress.counts() in text
    assert "Saved first.jpg.\nSaved second.jpg.\n" in text


def test_x_media_photos_confirm_complete_without_react_props(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    profile = "https://x.com/demo"
    single = f"{profile}/status/101"
    multi = f"{profile}/status/102"
    mixed = f"{profile}/status/103"
    rows_by_url = {
        single: [["101", [f"{single}/photo/1"], None, f"{single}/photo/1", ["photo"]]],
        multi: [
            [
                "102",
                [f"{multi}/photo/1", f"{multi}/photo/2", f"{multi}/photo/3"],
                None,
                f"{multi}/photo/1",
                ["photo"],
            ]
        ],
        mixed: [
            [
                "103",
                [f"{mixed}/photo/1", f"{mixed}/video/2"],
                None,
                f"{mixed}/photo/1",
                ["photo", "video"],
            ]
        ],
    }

    page = MagicMock(url="about:blank")
    article = MagicMock()
    article.locator.return_value.first.is_visible.return_value = True
    article.evaluate_all.side_effect = lambda *_args: rows_by_url[page.url]

    def open_target(_page, url, *_args):
        page.url = url

    saved_urls: list[str] = []

    def click_download(_page, _button, _timeout):
        saved_urls.append(page.url)
        if page.url == multi:
            return worker.DownloadResult(3, 3, "Saved 3 of 3 files. Dates set on 3.")
        return worker.DownloadResult(1, 1, "Saved file. Date set.")

    monkeypatch.setattr(worker, "open_target", open_target)
    monkeypatch.setattr(worker, "post_article", MagicMock(return_value=article))
    monkeypatch.setattr(worker, "resolved_attachments", MagicMock(return_value=None))
    monkeypatch.setattr(worker, "click_download", click_download)
    args = Namespace(
        pacing=worker.DownloadPacing(5, 0, 0, 0, 0),
        timeout=5,
        login_timeout=5,
        limit=None,
        max_posts=None,
        setup_only=False,
        webhook_url=None,
    )
    checkpoint = worker.Checkpoint(tmp_path / "state.json", {})
    progress = worker.RunProgress(profile, tmp_path / "summary.txt")
    targets = [
        worker.PostTarget(url, (f"{url}/photo/1",), kind="photo", tile=f"{url}/photo/1")
        for url in (single, multi, mixed)
    ]

    assert (
        worker.download_posts(
            page,
            iter(targets),
            args,
            lambda: False,
            checkpoint=checkpoint,
            progress=progress,
        )
        == 0
    )
    assert saved_urls == [
        single,
        multi,
        f"{mixed}/photo/1",
    ]
    assert progress.saved == 5
    assert progress.failures == 0
    assert progress.unfinished == set()
    stored = worker.read_checkpoint(checkpoint.path)
    assert stored is not None
    assert stored.is_complete("101", None)
    assert stored.is_complete("102", None)
    assert stored.is_complete("103", "photo")
    assert not stored.is_complete("103", "video")

    # Resuming the same photo pass skips all three completed selections cleanly.
    resumed = worker.RunProgress(profile, tmp_path / "summary2.txt")
    assert (
        worker.download_posts(
            page,
            iter(targets),
            args,
            lambda: False,
            checkpoint=stored,
            progress=resumed,
        )
        == 0
    )
    assert resumed.skipped == 3
    assert resumed.attempted == 0
    assert resumed.failures == 0


@pytest.mark.parametrize(
    ("links", "kinds"),
    [
        (["https://x.com/demo/status/201/photo/1"], ["photo", "video"]),
        (
            [
                "https://x.com/demo/status/201/photo/1",
                "https://x.com/demo/status/201/photo/3",
            ],
            ["photo"],
        ),
    ],
)
def test_x_incomplete_dom_catalog_stays_unconfirmed_for_retry(
    links: list[str],
    kinds: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    post = "https://x.com/demo/status/201"
    page = MagicMock(url="about:blank")
    article = MagicMock()
    article.locator.return_value.first.is_visible.return_value = True
    article.evaluate_all.return_value = [["201", links, None, links[0], kinds]]
    monkeypatch.setattr(
        worker, "open_target", lambda _page, url, *_args: setattr(page, "url", url)
    )
    monkeypatch.setattr(worker, "post_article", MagicMock(return_value=article))
    monkeypatch.setattr(worker, "resolved_attachments", MagicMock(return_value=None))
    monkeypatch.setattr(
        worker,
        "click_download",
        MagicMock(return_value=worker.DownloadResult(1, 1, "Saved file.")),
    )
    checkpoint = worker.Checkpoint(tmp_path / "state.json", {})
    progress = worker.RunProgress(post, tmp_path / "summary.txt")
    args = Namespace(timeout=5, login_timeout=5, limit=None)

    worker.download_post(
        page,
        worker.PostTarget(post, (links[0],), kind="photo", tile=links[0]),
        args,
        progress,
        checkpoint,
        lambda: False,
        attachment=None,
    )

    assert progress.failures == 1
    assert any("attachment count unconfirmed" in line for line in progress.results)
    assert not checkpoint.is_complete("201", "photo")


def test_x_resolved_attachments_targets_button_parent() -> None:
    button = MagicMock()
    button.evaluate.return_value = ["photo", "video"]
    post = "https://x.com/demo/status/101"

    result = twitter_posts_auto.resolved_attachments(button, post, 5)

    assert result == [
        twitter_posts_auto.Attachment(0, "photo", f"{post}/photo/1"),
        twitter_posts_auto.Attachment(1, "video", f"{post}/video/2"),
    ]
    script = button.evaluate.call_args.args[0]
    assert "button.parentElement || button" in script
    assert "target.dispatchEvent" in script


def test_x_logs_attachment_and_full_scan_post_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    profile = "https://x.com/demo"
    post_one = f"{profile}/status/101"
    post_two = f"{profile}/status/102"
    post_three = f"{profile}/status/103"
    rows_by_url = {
        post_two: [
            [
                "102",
                [f"{post_two}/photo/1", f"{post_two}/photo/2", f"{post_two}/photo/3"],
                None,
                f"{post_two}/photo/1",
                ["photo"],
            ]
        ],
        post_three: [
            [
                "103",
                [
                    f"{post_three}/photo/1",
                    f"{post_three}/video/2",
                    f"{post_three}/photo/3",
                ],
                None,
                f"{post_three}/photo/1",
                ["photo", "video"],
            ]
        ],
    }

    listing = MagicMock(url="about:blank")
    listing.is_closed.return_value = False
    existing = MagicMock()
    context = MagicMock(pages=[existing])
    context.new_page.return_value = listing
    playwright = MagicMock()
    chromium = playwright.return_value.__enter__.return_value.chromium
    chromium.connect_over_cdp.return_value.contexts = [context]
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(sync_playwright=playwright, Error=RuntimeError),
    )
    monkeypatch.setattr(
        worker.media_downloader, "ensure_chrome", lambda *args: ("local", None)
    )
    monkeypatch.setattr(
        worker.media_downloader, "restore_default_download_behavior", MagicMock()
    )
    monkeypatch.setattr(
        worker,
        "verify_media_downloader_extension",
        MagicMock(return_value=(True, "Ready")),
    )
    (tmp_path / "manifest.json").write_text("{}")

    # Pre-seed post 101 as already completed so totals reflect 3 found / 2 to download.
    worker.Checkpoint(
        worker.checkpoint_path("demo", tmp_path), {}, {"101": None}
    ).save()

    targets = [
        worker.PostTarget(url, (f"{url}/photo/1",), kind="photo", tile=f"{url}/photo/1")
        for url in (post_one, post_two, post_three)
    ]
    monkeypatch.setattr(worker, "profile_posts", lambda *args: iter(targets))

    article = MagicMock()
    article.locator.return_value.first.is_visible.return_value = True
    article.evaluate_all.side_effect = lambda *_args: rows_by_url[listing.url]
    monkeypatch.setattr(
        worker,
        "open_target",
        lambda _page, url, *_args: setattr(listing, "url", url),
    )
    monkeypatch.setattr(worker, "post_article", MagicMock(return_value=article))
    monkeypatch.setattr(worker, "resolved_attachments", MagicMock(return_value=None))
    monkeypatch.setattr(
        worker,
        "click_download",
        MagicMock(return_value=worker.DownloadResult(1, 1, "Saved file.")),
    )
    summary_path = tmp_path / "summary.txt"
    progress = worker.RunProgress(profile, summary_path)
    args = Namespace(
        url=profile,
        state_dir=tmp_path,
        extension_dir=tmp_path,
        reload_chrome_extension=False,
        chrome_bin="chrome",
        profile_dir=tmp_path,
        cdp_port=1,
        setup_only=False,
        fresh=False,
        scan_mode="full-first",
        scan_source="media",
        media_type="photos",
        include_reposts=False,
        pacing=worker.DownloadPacing(5, 0, 0, 0, 0),
        timeout=5,
        login_timeout=5,
        max_posts=None,
        limit=None,
        webhook_url=None,
    )

    with caplog.at_level("INFO"):
        assert worker.run(args, lambda: False, progress) == 0

    messages = [record.getMessage() for record in caplog.records]
    assert "Collected 3 post(s): 2 to download, 1 already completed." in messages
    assert f"Post 1 of 2: {post_two}" in messages
    assert f"Post 2 of 2: {post_three}" in messages
    assert f"Opening photo attachment 1 of 3 in {post_two}" in messages
    assert f"Opening photo attachment 2 of 3 in {post_two}" in messages
    assert f"Opening photo attachment 3 of 3 in {post_two}" in messages
    assert f"Opening photo 1 of 2 (attachment 1 of 3) in {post_three}" in messages
    assert f"Opening photo 2 of 2 (attachment 3 of 3) in {post_three}" in messages
    summary_text = summary_path.read_text(encoding="utf-8")
    assert "Posts attempted: 2 of 2\n" in summary_text
    assert "Completed posts skipped: 1\n" in summary_text


def test_x_configure_logging_matches_ig_format_and_captures_browser_logs(
    tmp_path: Path,
) -> None:
    import logging
    import re

    log_file = tmp_path / "twitter_posts_auto.log"
    root = logging.getLogger()
    old_root_handlers = list(root.handlers)
    old_root_level = root.level
    old_browser_handlers = list(twitter_posts_auto.browser_log.handlers)
    try:
        twitter_posts_auto.configure_logging(
            log_file, verbose=False, console=False, append=False
        )
        logging.info("Saved https://x.com/demo/status/1 (Saved 1 of 1 files.)")
        twitter_posts_auto.browser_log.info("[console.log] [mediadownloader] ready")
        for handler in root.handlers:
            handler.flush()

        lines = log_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert re.match(r"^\d{2}:\d{2}:\d{2} INFO Saved https://x\.com/", lines[0])
        assert re.match(
            r"^\d{2}:\d{2}:\d{2} INFO \[console\.log\] \[mediadownloader\] ready$",
            lines[1],
        )

        # Append mode preserves existing content (used by twitter_auto TUI).
        twitter_posts_auto.configure_logging(
            log_file, verbose=True, console=False, append=True
        )
        logging.info("Second line")
        for handler in root.handlers:
            handler.flush()
        appended = log_file.read_text(encoding="utf-8").splitlines()
        assert len(appended) == 3
        assert appended[-1].endswith("INFO Second line")
    finally:
        for handler in list(root.handlers):
            handler.close()
        root.handlers[:] = old_root_handlers
        root.setLevel(old_root_level)
        twitter_posts_auto.browser_log.handlers[:] = old_browser_handlers


def test_x_summary_includes_ig_style_bottom_summary(tmp_path: Path) -> None:
    summary_path = tmp_path / "twitter_posts_auto_summary.txt"
    progress = twitter_posts_auto.RunProgress(
        "https://x.com/demo", summary_path, batch_size=5
    )
    progress.attempted = 7
    progress.saved_posts = 6
    progress.saved = 12
    progress.expected = 12
    progress.warnings = 1
    progress.record("- Batch 2, Post 1: https://x.com/demo/status/6 media: 2/2")
    progress.update("Running", "Waiting 10s before the next download.")

    text = summary_path.read_text(encoding="utf-8")
    assert "Posts attempted: 7\n" in text
    assert "Summary:\n" in text
    assert "  Status: running (elapsed: " in text
    assert (
        "  Downloaded: 6 posts, 12 media files (expected 12 — MATCH) across 2 batches"
        in text
    )
    assert "  Issues: 1 warning, 0 errors, 0 mismatches" in text
    assert "  Note: Waiting 10s before the next download." in text
    assert not progress.finalized

    progress.update("Finished", progress.counts())
    assert progress.finalized


def test_x_launcher_matches_ig_layout_and_handles_rapid_wrapped_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url="https://x.com/NASA")

    async def scenario() -> None:
        async with app.run_test(size=(80, 16)) as pilot:
            assert (
                app.query_one("#log-pane").border_title
                == "Live Log — twitter_posts_auto.log"
            )
            assert (
                app.query_one("#summary-pane").border_title
                == "Live Summary — twitter_posts_auto_summary.txt"
            )
            log = app.query_one("#log-stream", RichLog)
            summary = app.query_one("#summary-scroll", VerticalScroll)
            assert log.max_lines is None
            assert app.query_one("#copy-log", Button).has_class("copy-btn")
            assert app.query_one("#copy-summary", Button).has_class("copy-btn")

            app.query_one("#setup-view").add_class("hidden")
            app.query_one("#run-view").remove_class("hidden")
            app.proc = MagicMock(returncode=None)
            try:
                # Rapid consecutive polls with wrapped lines before any pause.
                summary_lines: list[str] = []
                for batch in range(6):
                    with app.log_file.open("a", encoding="utf-8") as output:
                        output.writelines(
                            f"12:00:0{batch} INFO Saved https://x.com/NASA/status/{batch}{i} "
                            + ("x" * 60)
                            + "\n"
                            for i in range(6)
                        )
                    summary_lines.extend(
                        f"- Batch {batch + 1}, Post {i + 1}: https://x.com/NASA/status/{batch}{i} media: 2/2"
                        for i in range(6)
                    )
                    app.summary_file.write_text(
                        "\n".join(summary_lines)
                        + "\n\nSummary:\n  Status: running (elapsed: 5s)\n",
                        encoding="utf-8",
                    )
                    app._poll_run()

                await pilot.pause()
                await pilot.pause()
                await pilot.pause()
                assert log.max_scroll_y > 0 and summary.max_scroll_y > 0
                assert log.scroll_y == log.max_scroll_y
                assert summary.scroll_y == summary.max_scroll_y
            finally:
                app.proc = None

    asyncio.run(scenario())


def test_x_discord_notifications_cover_item_failures_warnings_and_run_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    sent: list[tuple[str, str, str]] = []

    def fake_send_discord(
        webhook_url: str | None,
        message: str,
        dry_run: bool = False,
        *,
        user_agent: str = "ig-posts-auto/1.0",
    ) -> bool:
        assert not dry_run
        sent.append((webhook_url or "", message, user_agent))
        return True

    monkeypatch.setattr(worker.media_downloader, "send_discord", fake_send_discord)

    profile = "https://x.com/demo"
    post_fail = f"{profile}/status/301"
    post_warn = f"{profile}/status/302"
    post_err = f"{profile}/status/303"
    page = MagicMock(url=profile)
    article = MagicMock()
    article.locator.return_value.first.is_visible.return_value = True

    def open_target(_page, url, *_args):
        if url == post_err:
            raise RuntimeError("Post failed to load")
        page.url = url

    def inventory(_button, post, _timeout):
        return [worker.Attachment(0, "photo", f"{post}/photo/1")]

    def click_download(_page, _button, _timeout):
        if page.url == post_fail:
            return worker.DownloadResult(0, 1, "Only 0 of 1 files saved.")
        if page.url == f"{post_fail}/photo/1":
            return worker.DownloadResult(0, 1, "Download failed: network error.")
        if page.url == post_warn:
            return worker.DownloadResult(1, 1, "Saved file. Date not set: no exiftool.")
        return worker.DownloadResult(1, 1, "Saved file. Date set.")

    monkeypatch.setattr(worker, "open_target", open_target)
    monkeypatch.setattr(worker, "post_article", MagicMock(return_value=article))
    monkeypatch.setattr(worker, "resolved_attachments", inventory)
    monkeypatch.setattr(worker, "click_download", click_download)

    args = Namespace(
        url=profile,
        pacing=worker.DownloadPacing(5, 0, 0, 0, 0),
        timeout=5,
        login_timeout=5,
        limit=None,
        max_posts=None,
        setup_only=False,
        webhook_url="https://discord.example/webhook",
    )
    progress = worker.RunProgress(profile, tmp_path / "summary.txt")
    targets = [worker.PostTarget(url) for url in (post_fail, post_warn, post_err)]

    rc = worker.download_posts(
        page, iter(targets), args, lambda: False, progress=progress
    )
    assert rc == 1
    assert all(ua == "twitter-posts-auto/1.0" for _, _, ua in sent)
    messages = [msg for _, msg, _ in sent]
    assert any(
        msg.startswith(f"❌ Download failed on {post_fail}/photo/1:")
        for msg in messages
    )
    assert any(
        msg.startswith(f"⚠️ Downloaded with warning on {post_warn}:") for msg in messages
    )
    assert any(
        msg.startswith(f"❌ Could not download {post_err}: Post failed to load")
        for msg in messages
    )
    assert messages[-1].startswith(
        f"⚠️ X media download finished with unfinished downloads for @demo ({profile})"
    )
    assert "Warnings: 1." in messages[-1]
    assert "Errors: 2." in messages[-1]


def test_x_format_run_notification_matches_ig_emojis() -> None:
    profile = "https://x.com/NASA"
    progress = twitter_posts_auto.RunProgress(profile, batch_size=5)
    progress.attempted = 4
    progress.saved_posts = 3
    progress.saved = 7
    progress.expected = 7

    ok_msg = twitter_posts_auto.format_run_notification("finished", profile, progress)
    assert ok_msg.startswith(f"✅ All X media downloaded for @NASA ({profile})")
    assert "3 post(s), 7 media downloaded across 1 batch" in ok_msg

    paused_msg = twitter_posts_auto.format_run_notification("paused", profile, progress)
    assert paused_msg.startswith(f"⏸️ Paused X media download for @NASA ({profile})")
    assert "Re-run with the same URL to resume." in paused_msg


def test_x_thread_parser_finds_root_ignores_fan_replies_and_detects_branches() -> None:
    cell = twitter_posts_auto.ThreadCell
    # Ancestor chain has another user's post (10) above two contiguous author posts (11, 12) above focal (13).
    cells = [
        cell("post", "10", "someone_else", connects_below=True),
        cell("post", "11", "demo", connects_below=True),
        cell("post", "12", "demo", connects_below=True),
        cell("post", "13", "demo", is_main=True),
        # Cluster 1: linear continuation 14 -> 15 by author
        cell("post", "14", "demo", connects_below=True),
        cell("post", "15", "demo", connects_above=True),
        # Cluster 2: fan reply 20 with author replying to the fan (21) -> must be ignored!
        cell("post", "20", "fan_user", connects_below=True),
        cell("post", "21", "demo", connects_above=True),
        # Stop marker ("Discover more"): later author post 99 must be ignored!
        cell("stop"),
        cell("post", "99", "demo"),
    ]
    top = twitter_posts_auto.topmost_same_author_ancestor(cells, "13", "demo")
    assert top is not None and top.post_id == "11"

    clusters, reached_stop = twitter_posts_auto.direct_same_author_reply_clusters(
        cells, "13", "demo"
    )
    assert reached_stop is True
    assert len(clusters) == 1
    assert [c.post_id for c in clusters[0]] == ["14", "15"]

    # Two separate unlinked author reply clusters below focal post 13 -> branch detected.
    branching = [
        cell("post", "13", "demo", is_main=True),
        cell("post", "14", "demo"),
        cell("separator"),
        cell("post", "15", "demo"),
    ]
    branch_clusters, _ = twitter_posts_auto.direct_same_author_reply_clusters(
        branching, "13", "demo"
    )
    assert len(branch_clusters) == 2
    assert [c[0].post_id for c in branch_clusters] == ["14", "15"]


def test_x_discover_self_thread_walks_up_skips_text_and_stops_on_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = twitter_posts_auto
    cell = worker.ThreadCell
    base = "https://x.com/demo/status"

    # Thread structure:
    # 100 (photo) -> 101 (text-only) -> 102 (photo) -> branches into 103 and 104 by @demo
    # Plus fan reply 200 -> @demo reply 201 under 100 (must NOT count as branch).
    pages_by_url = {
        f"{base}/101": [
            cell(
                "post",
                "100",
                "demo",
                media=(f"{base}/100/photo/1",),
                kinds=("photo",),
                connects_below=True,
            ),
            cell("post", "101", "demo", is_main=True),
            cell(
                "post", "102", "demo", media=(f"{base}/102/photo/1",), kinds=("photo",)
            ),
            cell("stop"),
        ],
        f"{base}/100": [
            cell(
                "post",
                "100",
                "demo",
                is_main=True,
                media=(f"{base}/100/photo/1",),
                kinds=("photo",),
            ),
            cell("post", "101", "demo"),
            cell("post", "200", "fan", connects_below=True),
            cell("post", "201", "demo", connects_above=True),
            cell("stop"),
        ],
        f"{base}/102": [
            cell("post", "101", "demo", connects_below=True),
            cell(
                "post",
                "102",
                "demo",
                is_main=True,
                media=(f"{base}/102/photo/1",),
                kinds=("photo",),
            ),
            cell(
                "post", "103", "demo", media=(f"{base}/103/photo/1",), kinds=("photo",)
            ),
            cell("separator"),
            cell(
                "post", "104", "demo", media=(f"{base}/104/photo/1",), kinds=("photo",)
            ),
            cell("stop"),
        ],
    }

    page = MagicMock(url="about:blank")
    page.evaluate.return_value = 0

    def fake_open(_page, url, *_args):
        page.url = url

    monkeypatch.setattr(worker, "open_target", fake_open)
    monkeypatch.setattr(
        worker, "read_conversation_cells", lambda _page: pages_by_url[page.url]
    )

    args = Namespace(
        media_type="both",
        timeout=5,
        login_timeout=5,
        max_posts=None,
    )
    progress = worker.RunProgress(f"{base}/101", tmp_path / "summary.txt")

    targets = worker.discover_self_thread(
        page, f"{base}/101", args, lambda: False, progress
    )
    assert [t.url for t in targets] == [f"{base}/100", f"{base}/102"]
    assert progress.total_posts == 2


def test_x_launcher_follow_thread_checkbox_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url="https://x.com/NASA")

    async def scenario() -> None:
        async with app.run_test(size=(100, 40)) as pilot:
            thread_cb = app.query_one("#follow-thread", Checkbox)
            url_input = app.query_one("#url-input", Input)
            # Disabled for profile URLs.
            assert thread_cb.disabled
            assert "--thread" not in app._read_setup()[1]

            # Enabled for direct post URLs.
            url_input.value = "https://x.com/NASA/status/101"
            await pilot.pause()
            assert not thread_cb.disabled
            thread_cb.value = True
            await pilot.pause()
            assert "--thread" in app._read_setup()[1]

            # Disabled for single-attachment URLs (/photo/1).
            url_input.value = "https://x.com/NASA/status/101/photo/1"
            await pilot.pause()
            assert thread_cb.disabled
            assert "--thread" not in app._read_setup()[1]

    asyncio.run(scenario())


def test_x_history_url_normalization_and_multi_author_timeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = twitter_posts_auto
    assert worker.normalize_target("https://x.com/i/history") == worker.HISTORY_URL
    assert (
        worker.normalize_target("https://twitter.com/i/history/") == worker.HISTORY_URL
    )
    assert worker.is_history_url("https://x.com/i/history")
    assert not worker.is_history_url("https://x.com/NASA")
    assert (
        worker.format_target_label(worker.HISTORY_URL)
        == f"X history ({worker.HISTORY_URL})"
    )

    page = MagicMock()
    rows = [
        (
            "101",
            ["https://x.com/Alice/status/101/photo/1"],
            None,
            "https://x.com/Alice/status/101/photo/1",
            ["photo"],
        ),
        (
            "102",
            ["https://x.com/Bob/status/102/video/1"],
            None,
            "https://x.com/Bob/status/102/video/1",
            ["video"],
        ),
        (None, [], None, None, []),  # promoted/ad row
    ]
    page.locator.return_value.evaluate_all.return_value = rows
    monkeypatch.setattr(
        worker, "scroll_batches", lambda _page, read, _pause: iter((read(),))
    )

    all_posts = list(worker.timeline_posts(page, None, 5, lambda: False))
    assert [p.url for p in all_posts] == [
        "https://x.com/Alice/status/101",
        "https://x.com/Bob/status/102",
    ]
    photos_only = list(
        worker.timeline_posts(page, None, 5, lambda: False, kind="photo")
    )
    assert [p.url for p in photos_only] == ["https://x.com/Alice/status/101"]


def test_x_history_checkpoint_and_thread_expansion_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto

    with worker.history_checkpoint(tmp_path) as cp:
        assert cp.path == tmp_path / "x_history.json"
        cp.media["101"] = None
        cp.save()

    with worker.history_checkpoint(tmp_path) as cp:
        assert cp.is_complete("101", None)

    post_101 = worker.PostTarget("https://x.com/Alice/status/101", kinds=("photo",))
    post_201 = worker.PostTarget("https://x.com/Bob/status/201", kinds=("photo",))
    post_202 = worker.PostTarget("https://x.com/Bob/status/202", kinds=("photo",))

    discovered_calls: list[str] = []

    def fake_discover(
        _page, start_url, _args, _pause, _progress, *, set_total: bool = True
    ):
        assert set_total is False
        discovered_calls.append(start_url)
        return [post_201, post_202]

    monkeypatch.setattr(worker, "discover_self_thread", fake_discover)
    inventory = worker.profile_scan.LinkInventory(tmp_path / "x_history.txt")
    progress = worker.RunProgress(worker.HISTORY_URL, tmp_path / "summary.txt")
    args = Namespace(media_type="both", timeout=5, login_timeout=5, max_posts=None)

    expanded = list(
        worker.expand_self_threads(
            iter([post_101, post_202, post_201]),
            lambda: MagicMock(),
            args,
            lambda: False,
            progress,
            cp,
            inventory,
        )
    )
    # 101 was already completed in checkpoint -> no thread lookup; 202 expanded -> [201, 202]; duplicate 201 skipped.
    assert discovered_calls == [post_202.url]
    assert [item.url for item in expanded] == [post_101.url, post_201.url, post_202.url]
    assert (tmp_path / "x_history.txt").read_text(encoding="utf-8").splitlines() == [
        post_201.url,
        post_202.url,
    ]


def test_x_launcher_history_mode_locks_as_you_go_enables_thread_and_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader, "DEFAULT_STATE_DIR", tmp_path
    )
    history_cp = twitter_posts_auto.history_checkpoint_path()
    history_cp.write_text(
        json.dumps({"posts": {}, "media": {"101": None, "102": []}}),
        encoding="utf-8",
    )
    app = twitter_auto.TwitterAutoApp(
        tmp_path,
        initial_url="https://x.com/i/history",
        scan_mode="full-first",
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            assert app.query_one("#scan-source", Select).disabled
            assert app.query_one("#scan-mode", Select).disabled
            assert app.query_one("#scan-mode", Select).value == "as-you-go"
            assert app.query_one("#include-reposts", Checkbox).disabled
            assert not app.query_one("#follow-thread", Checkbox).disabled
            assert not app.query_one("#checkpoint-controls").has_class("hidden")
            assert str(app.query_one("#start", Button).label) == "Resume"
            assert "History progress (both) · 1 completed · 1 to check" in str(
                app.query_one("#checkpoint-info", Static).render()
            )

            app.query_one("#follow-thread", Checkbox).value = True
            app.query_one("#fresh-cb", Checkbox).value = True
            await pilot.pause()
            url, flags = app._read_setup()
            assert url == twitter_posts_auto.HISTORY_URL
            assert "--thread" in flags
            assert "--fresh" in flags
            assert "--scan-mode" not in flags

    asyncio.run(scenario())


def test_normalize_search_target_adds_f_media_and_handles_emojis() -> None:
    worker = twitter_posts_auto
    raw_no_f = "https://x.com/search?q=from%3Acupidbbl+%F0%9F%90%B6&src=typed_query"
    expected_dog = (
        "https://x.com/search?q=from%3Acupidbbl+%F0%9F%90%B6&src=typed_query&f=media"
    )
    assert worker.normalize_target(raw_no_f) == expected_dog
    assert worker.normalize_target(expected_dog) == expected_dog

    raw_two_emojis = (
        "https://x.com/search?q=from%3Acupidbbl+%F0%9F%90%B6%F0%9F%AB%A7"
        "&src=typed_query&f=media"
    )
    assert worker.normalize_target(raw_two_emojis) == raw_two_emojis

    # Literal unencoded emojis and non-media f= tab are both normalized to f=media.
    raw_literal = (
        "https://twitter.com/search?q=from:cupidbbl 🐶🫧&src=typed_query&f=live"
    )
    assert worker.normalize_target(raw_literal) == raw_two_emojis

    q1 = worker.search_query(expected_dog)
    q2 = worker.search_query(raw_two_emojis)
    assert q1 == "from:cupidbbl 🐶"
    assert q2 == "from:cupidbbl 🐶🫧"
    assert worker.is_search_url(raw_no_f)
    assert worker.search_key(q1) != worker.search_key(q2)
    assert "from:cupidbbl 🐶🫧" in worker.format_target_label(raw_two_emojis)

    with pytest.raises(ValueError, match="q="):
        worker.normalize_target("https://x.com/search?f=media")
    with pytest.raises(ValueError, match="q="):
        worker.normalize_target("https://x.com/search?q=+++&f=media")


def test_search_media_posts_scans_photo_and_video_tiles_across_authors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = twitter_posts_auto

    class FakeLocator:
        def __init__(self, hrefs: list[str] | None = None) -> None:
            self._hrefs = hrefs or []
            self.first = self

        def or_(self, _other: object) -> "FakeLocator":
            return self

        def wait_for(self, **_kwargs: object) -> None:
            return None

        def evaluate_all(self, _script: str) -> list[str]:
            return list(self._hrefs)

    class FakePage:
        def __init__(self, hrefs: list[str]) -> None:
            self._hrefs = hrefs

        def locator(self, _selector: str) -> FakeLocator:
            return FakeLocator(self._hrefs)

        def get_by_text(self, _pattern: object) -> FakeLocator:
            return FakeLocator()

        def evaluate(self, _script: str) -> None:
            return None

    hrefs = [
        "https://x.com/Alice/status/101/photo/1",
        "https://x.com/Bob/status/102/video/1",
        "https://x.com/Alice/status/101/photo/1",  # duplicate
        "https://x.com/Carol/status/103/photo/1",
    ]
    opened: list[str] = []
    monkeypatch.setattr(
        worker,
        "open_target",
        lambda _page, url, _timeout, _login: opened.append(url),
    )
    monkeypatch.setattr(
        worker,
        "scroll_batches",
        lambda _page, read_fn, _pause: iter([read_fn()]),
    )

    search_url = (
        "https://x.com/search?q=from%3Acupidbbl+%F0%9F%90%B6&src=typed_query&f=media"
    )
    args_both = Namespace(media_type="both", timeout=10, login_timeout=10)
    progress = worker.RunProgress(search_url, tmp_path / "summary.txt")
    results = list(
        worker.search_media_posts(
            FakePage(hrefs), search_url, args_both, lambda: False, progress
        )
    )
    assert opened == [search_url]
    assert [(r.url, r.tile, r.kinds) for r in results] == [
        (
            "https://x.com/Alice/status/101",
            "https://x.com/Alice/status/101/photo/1",
            ("photo",),
        ),
        (
            "https://x.com/Bob/status/102",
            "https://x.com/Bob/status/102/video/1",
            ("video",),
        ),
        (
            "https://x.com/Carol/status/103",
            "https://x.com/Carol/status/103/photo/1",
            ("photo",),
        ),
    ]

    args_videos = Namespace(media_type="videos", timeout=10, login_timeout=10)
    video_only = list(
        worker.search_media_posts(
            FakePage(hrefs), search_url, args_videos, lambda: False, progress
        )
    )
    assert [r.url for r in video_only] == ["https://x.com/Bob/status/102"]


def test_x_launcher_search_url_with_emojis_updates_f_media_and_enables_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twitter_auto.ig_auto, "load_dotenv_dict", lambda _path: {})
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader, "DEFAULT_STATE_DIR", tmp_path
    )

    raw_no_f = "https://x.com/search?q=from%3Acupidbbl+%F0%9F%90%B6&src=typed_query"
    norm_dog = (
        "https://x.com/search?q=from%3Acupidbbl+%F0%9F%90%B6&src=typed_query&f=media"
    )
    raw_two_emojis = (
        "https://x.com/search?q=from%3Acupidbbl+%F0%9F%90%B6%F0%9F%AB%A7"
        "&src=typed_query&f=media"
    )
    raw_literal = "https://x.com/search?q=from:cupidbbl 🐶🫧&src=typed_query"

    cp_path = twitter_posts_auto.search_checkpoint_path("from:cupidbbl 🐶")
    cp_path.write_text(
        json.dumps({"posts": {}, "media": {"501": None, "502": []}}),
        encoding="utf-8",
    )

    app = twitter_auto.TwitterAutoApp(tmp_path, initial_url=raw_no_f)

    async def scenario() -> None:
        async with app.run_test(size=(110, 40)) as pilot:
            await pilot.pause()
            assert not app.query_one("#start", Button).disabled
            assert app.query_one("#scan-source", Select).disabled
            assert not app.query_one("#scan-mode", Select).disabled
            assert app.query_one("#include-reposts", Checkbox).disabled
            assert not app.query_one("#follow-thread", Checkbox).disabled
            assert not app.query_one("#checkpoint-controls").has_class("hidden")
            assert str(app.query_one("#start", Button).label) == "Resume"
            assert "Search progress (both) · 1 completed · 1 to check" in str(
                app.query_one("#checkpoint-info", Static).render()
            )
            note = str(app.query_one("#url-note", Static).render())
            assert "from:cupidbbl 🐶" in note
            assert "f=media" in note

            app.query_one("#scan-mode", Select).value = "full-first"
            app.query_one("#follow-thread", Checkbox).value = True
            app.query_one("#fresh-cb", Checkbox).value = True
            await pilot.pause()
            url, flags = app._read_setup()
            assert url == norm_dog
            assert "--scan-mode" in flags and "full-first" in flags
            assert "--thread" in flags
            assert "--fresh" in flags

            # Switch to percent-encoded two-emoji search URL
            app.query_one("#url-input", Input).value = raw_two_emojis
            await pilot.pause()
            url2, _ = app._read_setup()
            assert url2 == raw_two_emojis
            assert "from:cupidbbl 🐶🫧" in str(
                app.query_one("#url-note", Static).render()
            )
            assert "No saved search progress yet." in str(
                app.query_one("#checkpoint-info", Static).render()
            )

            # Switch to literal unencoded emoji URL
            app.query_one("#url-input", Input).value = raw_literal
            await pilot.pause()
            url3, _ = app._read_setup()
            assert url3 == raw_two_emojis
            assert "Updated URL (f=media)" in str(
                app.query_one("#url-note", Static).render()
            )

    asyncio.run(scenario())


def test_twitter_auto_loads_and_persists_pacing_to_env_on_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in (
        "X_URL",
        "X_BATCH_SIZE",
        "X_ITEM_DELAY_MIN",
        "X_ITEM_DELAY_MAX",
        "X_DELAY_MIN",
        "X_DELAY_MAX",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# X config\n"
        "X_URL=https://x.com/NASA\n"
        "X_BATCH_SIZE=3\n"
        "X_ITEM_DELAY_MIN=2\n"
        "X_ITEM_DELAY_MAX=8\n"
        "X_DELAY_MIN=4\n"
        "X_DELAY_MAX=9\n"
        "IG_DELAY_MIN=7\n",
        encoding="utf-8",
    )

    class FakeProc:
        pid = 88888
        returncode: int | None = 0

        async def wait(self) -> int:
            return 0

    spawned: list[tuple[str, ...]] = []

    async def fake_spawn(*cmd: str, **_kwargs: object) -> FakeProc:
        spawned.append(cmd)
        return FakeProc()

    monkeypatch.setattr(twitter_auto.asyncio, "create_subprocess_exec", fake_spawn)

    write_calls: list[dict[str, str]] = []
    real_update = twitter_posts_auto.profile_scan.update_dotenv_values

    def spy_update(path: Path, updates: dict[str, str]) -> bool:
        write_calls.append(dict(updates))
        return real_update(path, updates)

    monkeypatch.setattr(
        twitter_posts_auto.profile_scan, "update_dotenv_values", spy_update
    )

    async def scenario() -> None:
        app = twitter_auto.TwitterAutoApp(tmp_path, env_file=env_file)
        async with app.run_test(size=(100, 44)) as pilot:
            await pilot.pause()
            # Pre-populated from .env
            assert app.query_one("#batch-size", Input).value == "3"
            assert app.query_one("#item-delay-min", Input).value == "2"
            assert app.query_one("#item-delay-max", Input).value == "8"
            assert app.query_one("#delay-min", Input).value == "4"
            assert app.query_one("#delay-max", Input).value == "9"

            # Starting without editing pacing does not rewrite .env.
            await app._start_run()
            assert write_calls == []
            assert len(spawned) == 1

            # Simulate finished run, change pacing, and start again to persist to .env.
            app.proc = None
            app.action_new_run()
            app.query_one("#batch-size", Input).value = "6"
            app.query_one("#item-delay-min", Input).value = "1"
            app.query_one("#item-delay-max", Input).value = "4"
            app.query_one("#delay-min", Input).value = "2"
            app.query_one("#delay-max", Input).value = "5"
            await pilot.pause()
            await app._start_run()
            assert len(write_calls) == 1
            assert len(spawned) == 2

    asyncio.run(scenario())

    saved = twitter_auto.ig_auto.load_dotenv_dict(env_file)
    assert saved["X_BATCH_SIZE"] == "6"
    assert saved["X_ITEM_DELAY_MIN"] == "1"
    assert saved["X_ITEM_DELAY_MAX"] == "4"
    assert saved["X_DELAY_MIN"] == "2"
    assert saved["X_DELAY_MAX"] == "5"
    assert saved["IG_DELAY_MIN"] == "7"
    assert "# X config" in env_file.read_text(encoding="utf-8")

    # Standalone worker DownloadPacing.from_env reads .env and lets CLI flags override.
    import argparse

    parser = argparse.ArgumentParser()
    twitter_posts_auto.add_pacing_arguments(parser)
    from_env_only = twitter_posts_auto.DownloadPacing.from_env(
        saved, parser.parse_args([])
    )
    assert from_env_only == twitter_posts_auto.DownloadPacing(
        batch_size=6,
        item_delay_min=1,
        item_delay_max=4,
        delay_min=2,
        delay_max=5,
    )
    overridden = twitter_posts_auto.DownloadPacing.from_env(
        saved, parser.parse_args(["--batch-size", "10", "--delay-max", "8"])
    )
    assert overridden == twitter_posts_auto.DownloadPacing(
        batch_size=10,
        item_delay_min=1,
        item_delay_max=4,
        delay_min=2,
        delay_max=8,
    )


def test_click_download_waits_for_hydration_probe_and_confirms_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    events: list[str] = []
    probe_results = iter([False, False, True, True])
    click_results = iter([False, True])

    class FakePage:
        def is_closed(self) -> bool:
            return False

        def wait_for_timeout(self, ms: float) -> None:
            events.append(f"wait:{int(ms)}")

    class FakeButton:
        def wait_for(self, *, state: str, timeout: float) -> None:
            assert state == "visible"
            assert timeout > 0

        def evaluate(self, script: str, *, timeout: float) -> bool:
            assert timeout > 0
            if script == twitter_posts_auto.CLICK_READY_PROBE_JS:
                result = next(probe_results)
                events.append(f"probe:{result}")
                return result
            if script == twitter_posts_auto.CLICK_BUTTON_JS:
                result = next(click_results)
                events.append(f"click:{result}")
                return result
            raise AssertionError(f"Unexpected evaluate script: {script}")

    toast = twitter_posts_auto.media_downloader.ToastState(
        "date_set", "Saved x.com/test.jpg. Date set.", "", 2
    )
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader,
        "install_toast_observer",
        lambda _page: events.append("install_observer"),
    )
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader,
        "read_toast",
        lambda _page: twitter_posts_auto.media_downloader.ToastState(
            "unknown", "", "", 1
        ),
    )
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader,
        "wait_for_download_toast",
        lambda _page, before, timeout: (toast, 1),
    )

    result = twitter_posts_auto.click_download(FakePage(), FakeButton(), timeout=5.0)
    assert result == twitter_posts_auto.DownloadResult(
        1, 1, "Saved x.com/test.jpg. Date set."
    )
    assert events == [
        "install_observer",
        "probe:False",
        "wait:150",
        "probe:False",
        "wait:150",
        "probe:True",
        "click:False",
        "wait:150",
        "probe:True",
        "click:True",
    ]


def test_click_download_stops_retrying_if_toast_already_advanced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    clicks = 0
    toast_seq = 1

    class FakePage:
        def is_closed(self) -> bool:
            return False

        def wait_for_timeout(self, _ms: float) -> None:
            raise AssertionError("Should not retry once toast sequence advanced")

    class FakeButton:
        def wait_for(self, *, state: str, timeout: float) -> None:
            return None

        def evaluate(self, script: str, *, timeout: float) -> bool:
            nonlocal clicks, toast_seq
            if script == twitter_posts_auto.CLICK_READY_PROBE_JS:
                return True
            clicks += 1
            toast_seq = 2
            return False

    monkeypatch.setattr(
        twitter_posts_auto.media_downloader, "install_toast_observer", lambda _p: None
    )
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader,
        "read_toast",
        lambda _p: twitter_posts_auto.media_downloader.ToastState(
            "progress", "Downloading...", "", toast_seq
        ),
    )
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader,
        "wait_for_download_toast",
        lambda _p, _b, _t: (
            twitter_posts_auto.media_downloader.ToastState(
                "date_set", "Saved x.com/test.jpg. Date set.", "", 3
            ),
            1,
        ),
    )

    result = twitter_posts_auto.click_download(FakePage(), FakeButton(), timeout=5.0)
    assert clicks == 1
    assert result.saved == 1


def test_click_download_raises_runtime_error_when_clicks_stay_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    now = [100.0]
    monkeypatch.setattr(twitter_posts_auto.time, "monotonic", lambda: now[0])

    class FakePage:
        def is_closed(self) -> bool:
            return False

        def wait_for_timeout(self, ms: float) -> None:
            now[0] += ms / 1000.0

    class FakeButton:
        def wait_for(self, *, state: str, timeout: float) -> None:
            return None

        def evaluate(self, script: str, *, timeout: float) -> bool:
            assert script == twitter_posts_auto.CLICK_READY_PROBE_JS
            return False

    monkeypatch.setattr(
        twitter_posts_auto.media_downloader, "install_toast_observer", lambda _p: None
    )
    monkeypatch.setattr(
        twitter_posts_auto.media_downloader,
        "read_toast",
        lambda _p: twitter_posts_auto.media_downloader.ToastState("unknown", "", "", 0),
    )

    with pytest.raises(RuntimeError, match="blocked clicks"):
        twitter_posts_auto.click_download(FakePage(), FakeButton(), timeout=0.3)


def test_search_media_tile_downloads_directly_on_grid_without_detail_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    post1 = "https://x.com/archive4itzy/status/101"
    post2 = "https://x.com/archive4itzy/status/102"
    tile1 = f"{post1}/photo/1"
    tile2 = f"{post2}/photo/1"

    listing = MagicMock(url="https://x.com/search?q=from%3Aarchive4itzy&f=media")
    tile_buttons: dict[str, MagicMock] = {}
    hovered: list[str] = []

    def fake_tile_link(_page: object, tile: str) -> MagicMock:
        link = MagicMock()
        link.hover.side_effect = lambda **_kw: hovered.append(tile)
        btn = tile_buttons.setdefault(tile, MagicMock())
        btn.is_visible.return_value = True
        link.locator.return_value = btn
        return link

    detail_opened = False

    def fail_detail_tab() -> MagicMock:
        nonlocal detail_opened
        detail_opened = True
        raise AssertionError("Should not open a detail tab for direct grid downloads")

    summaries_during_wait: list[str] = []
    progress = worker.RunProgress(listing.url, tmp_path / "summary.txt")

    def fake_sleep(seconds: float, stop_check=None) -> bool:
        assert seconds == 12
        assert progress.path is not None
        summaries_during_wait.append(progress.path.read_text(encoding="utf-8"))
        return bool(stop_check and stop_check())

    clicks = iter(
        [
            worker.DownloadResult(1, 1, "Saved x.com/one.jpg. Date set."),
            worker.DownloadResult(2, 2, "Saved 2 of 2 files. Dates set."),
        ]
    )
    monkeypatch.setattr(worker, "tile_link", fake_tile_link)
    monkeypatch.setattr(worker, "resolved_attachments", MagicMock(return_value=None))
    monkeypatch.setattr(worker, "click_download", lambda _p, _b, _t: next(clicks))
    monkeypatch.setattr(worker.media_downloader, "sleep_interruptible", fake_sleep)

    args = Namespace(
        pacing=worker.DownloadPacing(5, 12, 12, 0, 0),
        timeout=5,
        login_timeout=5,
        limit=None,
        max_posts=None,
        setup_only=False,
        webhook_url=None,
    )
    checkpoint = worker.Checkpoint(tmp_path / "state.json", {})
    targets = [
        worker.PostTarget(post1, (tile1,), kind=None, kinds=("photo",), tile=tile1),
        worker.PostTarget(post2, (tile2,), kind=None, kinds=("photo",), tile=tile2),
    ]

    assert (
        worker.download_posts(
            listing,
            iter(targets),
            args,
            lambda: False,
            checkpoint=checkpoint,
            progress=progress,
            detail_tab=fail_detail_tab,
        )
        == 0
    )
    assert not detail_opened
    assert hovered == [tile1, tile2]
    assert len(summaries_during_wait) == 1
    assert "Posts attempted: 2\n" in summaries_during_wait[0]
    assert (
        "  Downloaded: 1 post, 1 media file (expected 1 — MATCH) across 1 batch"
        in summaries_during_wait[0]
    )
    assert "  Note: Waiting 12s before the next download." in summaries_during_wait[0]

    final_summary = (tmp_path / "summary.txt").read_text(encoding="utf-8")
    assert (
        "  Downloaded: 2 posts, 3 media files (expected 3 — MATCH) across 1 batch"
        in final_summary
    )
    assert progress.saved_posts == 2
    assert progress.saved == 3
    assert checkpoint.is_complete("101", None)
    assert checkpoint.is_complete("102", None)
    assert "event.preventDefault();" in worker.CLICK_READY_PROBE_JS


def test_x_multimedia_carousels_download_from_post_button_without_react_props(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    profile = "https://x.com/cupidbbl"
    multi_video = f"{profile}/status/201"
    mixed_post = f"{profile}/status/202"
    carousel = f"{profile}/status/203"
    rows_by_url = {
        multi_video: [
            [
                "201",
                [f"{multi_video}/video/1", f"{multi_video}/video/2"],
                None,
                multi_video,
                ["video"],
            ]
        ],
        mixed_post: [
            [
                "202",
                [f"{mixed_post}/video/1", f"{mixed_post}/photo/2"],
                None,
                f"{mixed_post}/photo/2",
                ["video", "photo"],
            ]
        ],
        carousel: [
            [
                "203",
                [f"{carousel}/photo/{i}" for i in range(1, 6)],
                None,
                f"{carousel}/photo/1",
                ["photo"],
            ]
        ],
    }

    page = MagicMock(url="about:blank")
    post_button = MagicMock(name="post_button")
    post_button.is_visible.return_value = True
    article = MagicMock()
    article.locator.return_value.first = post_button
    article.evaluate_all.side_effect = lambda *_args: rows_by_url[page.url]

    opened: list[str] = []
    clicked: list[tuple[str, object]] = []

    def open_target(_page, url, *_args):
        opened.append(url)
        page.url = url

    counts = {multi_video: 2, mixed_post: 2, carousel: 5}

    def click_download(_page, button, _timeout):
        clicked.append((page.url, button))
        n = counts[page.url]
        return worker.DownloadResult(n, n, f"Saved {n} of {n} files. Dates set on {n}.")

    monkeypatch.setattr(worker, "open_target", open_target)
    monkeypatch.setattr(worker, "post_article", MagicMock(return_value=article))
    monkeypatch.setattr(worker, "resolved_attachments", MagicMock(return_value=None))
    monkeypatch.setattr(worker, "click_download", click_download)

    args = Namespace(
        pacing=worker.DownloadPacing(5, 0, 0, 0, 0),
        timeout=5,
        login_timeout=5,
        limit=10,
        max_posts=None,
        setup_only=False,
        webhook_url=None,
    )
    checkpoint = worker.Checkpoint(tmp_path / "state.json", {})
    progress = worker.RunProgress(profile, tmp_path / "summary.txt")
    targets = [
        worker.PostTarget(
            multi_video,
            (f"{multi_video}/video/1",),
            kind="video",
            kinds=("video",),
            tile=f"{multi_video}/video/1",
        ),
        worker.PostTarget(
            mixed_post,
            (f"{mixed_post}/video/1",),
            kind=None,
            kinds=("video",),
            tile=f"{mixed_post}/video/1",
        ),
        worker.PostTarget(
            carousel,
            (f"{carousel}/photo/1",),
            kind="photo",
            kinds=("photo",),
            tile=f"{carousel}/photo/1",
        ),
    ]

    assert (
        worker.download_posts(
            page,
            iter(targets),
            args,
            lambda: False,
            checkpoint=checkpoint,
            progress=progress,
        )
        == 0
    )
    assert opened == [multi_video, mixed_post, carousel]
    assert clicked == [
        (multi_video, post_button),
        (mixed_post, post_button),
        (carousel, post_button),
    ]
    assert progress.saved_posts == 3
    assert progress.saved == 9
    assert progress.failures == 0
    assert checkpoint.is_complete("201", None)
    assert checkpoint.is_complete("202", None)
    assert checkpoint.is_complete("203", None)


def test_x_grid_tile_zero_saved_retries_actual_post_button_instead_of_viewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    worker = twitter_posts_auto
    post = "https://x.com/cupidbbl/status/301"
    tile = f"{post}/video/1"

    listing = MagicMock(url="https://x.com/search?q=from%3Acupidbbl&f=media")
    detail = MagicMock(url="about:blank")
    tile_btn = MagicMock(name="tile_btn")
    tile_btn.is_visible.return_value = True
    tile_anchor = MagicMock()
    tile_anchor.locator.return_value = tile_btn

    post_btn = MagicMock(name="post_btn")
    post_btn.is_visible.return_value = True
    article = MagicMock()
    article.locator.return_value.first = post_btn
    article.evaluate_all.return_value = [
        ["301", [f"{post}/video/1", f"{post}/video/2"], None, post, ["video"]]
    ]

    opened: list[str] = []
    clicks: list[object] = []

    def open_target(target_page, url, *_args):
        opened.append(url)
        target_page.url = url

    def click_download(_page, button, _timeout):
        clicks.append(button)
        if button is tile_btn:
            return worker.DownloadResult(0, 2, "Only 0 of 2 files saved.")
        return worker.DownloadResult(2, 2, "Saved 2 of 2 files. Dates set on 2.")

    monkeypatch.setattr(worker, "tile_link", lambda _p, _t: tile_anchor)
    monkeypatch.setattr(worker, "open_target", open_target)
    monkeypatch.setattr(worker, "post_article", MagicMock(return_value=article))
    monkeypatch.setattr(worker, "resolved_attachments", MagicMock(return_value=None))
    monkeypatch.setattr(worker, "click_download", click_download)

    args = Namespace(
        pacing=worker.DownloadPacing(5, 0, 0, 0, 0),
        timeout=5,
        login_timeout=5,
        limit=None,
        max_posts=None,
        setup_only=False,
        webhook_url=None,
    )
    checkpoint = worker.Checkpoint(tmp_path / "state.json", {})
    progress = worker.RunProgress(listing.url, tmp_path / "summary.txt")
    target = worker.PostTarget(post, (tile,), kind=None, kinds=("video",), tile=tile)

    assert (
        worker.download_posts(
            listing,
            iter([target]),
            args,
            lambda: False,
            checkpoint=checkpoint,
            progress=progress,
            detail_tab=lambda: detail,
        )
        == 0
    )
    assert opened == [post]
    assert clicks == [tile_btn, post_btn]
    assert checkpoint.is_complete("301", None)
    assert progress.saved == 2
    assert progress.saved_posts == 1
    assert progress.failures == 0


def test_wait_for_download_toast_extends_deadline_for_multi_file_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    md = twitter_posts_auto.media_downloader
    now = 100.0
    reads = 0

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def fake_read_toast(_page: object) -> object:
        nonlocal reads
        reads += 1
        if reads == 1:
            return md.ToastState(
                "progress",
                "Downloading 5 files… The dates are set when they are done.",
                "",
                seq=2,
            )
        if now >= 70.0 + 100.0:
            return md.ToastState(
                "date_set",
                "Saved 5 of 5 files. Dates set on 5.",
                "rgb(0, 186, 124)",
                seq=3,
            )
        return md.ToastState(
            "progress",
            "Downloading 5 files… The dates are set when they are done.",
            "",
            seq=2,
        )

    monkeypatch.setattr(md.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(md.time, "sleep", fake_sleep)
    monkeypatch.setattr(md, "read_toast", fake_read_toast)

    toast, expected = md.wait_for_download_toast(
        object(), before_seq=1, timeout_s=45.0, poll_s=10.0
    )
    assert toast is not None
    assert toast.kind == "date_set"
    assert expected == 5
    assert now == 170.0
