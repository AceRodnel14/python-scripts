import asyncio
import inspect
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Button, Input

from chrome_extension_media_downloader import (
    ig_auto,
    ig_highlights_auto,
    ig_posts_auto,
    ig_reels_auto,
    ig_stories_auto,
)


def test_ig_auto_default_url_is_empty_input_with_home_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("URL", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(initial_url="", env_file=empty_env)
        async with app.run_test() as pilot:
            url_input = app.query_one("#url-input", Input)
            start_btn = app.query_one("#start-btn", Button)

            assert url_input.value == ""
            assert url_input.placeholder == ig_auto.DEFAULT_URL
            assert not start_btn.disabled
            assert app.selected_action_key == "stories"
            assert ig_auto.resolve_effective_url(url_input.value) == ig_auto.DEFAULT_URL

            # Simulating paste into the empty input does not append to the default URL.
            url_input.value = "https://www.instagram.com/example_user/"
            await pilot.pause()
            assert app.current_detection.kind == "profile"
            assert app.selected_action_key == "posts"

            # Clearing the input falls back to the default home URL again.
            url_input.value = ""
            await pilot.pause()
            assert app.current_detection.kind == "home"
            assert app.selected_action_key == "stories"
            assert not start_btn.disabled

    asyncio.run(scenario())


def test_ig_auto_copy_buttons_copy_log_and_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("URL", raising=False)
    monkeypatch.setattr(ig_auto, "copy_text_to_system_clipboard", lambda _text: False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(initial_url="", env_file=empty_env)
        async with app.run_test() as pilot:
            app.query_one("#setup-view").add_class("hidden")
            app.query_one("#run-view").remove_class("hidden")
            app.log_text_chunks = ["line 1\n", "line 2\n"]
            app.last_summary_text = "Status: completed\nSaved: 3\n"
            await pilot.pause()

            await pilot.click("#copy-log-btn")
            assert app.clipboard == "line 1\nline 2\n"

            await pilot.click("#copy-summary-btn")
            assert app.clipboard == "Status: completed\nSaved: 3\n"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "module",
    [ig_posts_auto, ig_reels_auto, ig_stories_auto, ig_highlights_auto],
)
def test_check_media_downloader_extension_entries(module: Any) -> None:
    ok, msg = module.check_media_downloader_extension_entries([])
    assert not ok
    assert "not installed" in msg.lower()

    ok, msg = module.check_media_downloader_extension_entries(
        [{"id": "abc", "name": "Other Extension", "state": "ENABLED"}]
    )
    assert not ok
    assert "not installed" in msg.lower()

    ok, msg = module.check_media_downloader_extension_entries(
        [{"id": "md1", "name": "Media Downloader", "state": "DISABLED"}]
    )
    assert not ok
    assert "not enabled" in msg.lower()

    ok, msg = module.check_media_downloader_extension_entries(
        [
            {"id": "abc", "name": "Other Extension", "state": "ENABLED"},
            {"id": "md1", "name": "Media Downloader", "state": "ENABLED"},
        ]
    )
    assert ok
    assert "md1" in msg


def test_story_fingerprint_changed() -> None:
    fn = ig_stories_auto.story_fingerprint_changed
    # Timestamp changed on same /stories/<user>/ URL
    assert fn(
        ("2026-11-30T07:05:03.000Z", "blob:https://www.instagram.com/a"),
        ("2026-11-30T08:34:10.000Z", "blob:https://www.instagram.com/b"),
    )
    # Same second, different media src
    assert fn(
        ("2026-11-30T07:05:03.000Z", "https://cdn.example/1.jpg"),
        ("2026-11-30T07:05:03.000Z", "https://cdn.example/2.jpg"),
    )
    # Initial buffering: media populates for the same slide -> not an advance
    assert not fn(
        ("2026-11-30T07:05:03.000Z", ""),
        ("2026-11-30T07:05:03.000Z", "blob:https://www.instagram.com/a"),
    )
    # Transient empty media on same slide -> not an advance
    assert not fn(
        ("2026-11-30T07:05:03.000Z", "blob:https://www.instagram.com/a"),
        ("2026-11-30T07:05:03.000Z", ""),
    )
    # Sponsored slide (no timestamp) -> normal slide and vice versa
    assert fn(
        ("", "https://cdn.example/ad.jpg"),
        ("2026-11-30T09:00:00.000Z", "https://cdn.example/story.jpg"),
    )
    assert fn(
        ("2026-11-30T09:00:00.000Z", "https://cdn.example/story.jpg"),
        ("", "https://cdn.example/ad.jpg"),
    )
    # Transient empty DOM -> not an advance
    assert not fn(("2026-11-30T07:05:03.000Z", "blob:a"), ("", ""))
    # Identical slide -> not an advance
    assert not fn(
        ("2026-11-30T07:05:03.000Z", "blob:a"),
        ("2026-11-30T07:05:03.000Z", "blob:a"),
    )


def test_wait_for_story_advance_detects_same_url_slide_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePage:
        url = "https://www.instagram.com/stories/example_user/"

    page = FakePage()
    fps = iter(
        [
            ("2026-11-30T07:05:03.000Z", "blob:https://www.instagram.com/1"),
            ("2026-11-30T08:34:10.000Z", "blob:https://www.instagram.com/2"),
        ]
    )
    monkeypatch.setattr(ig_stories_auto, "read_story_fingerprint", lambda _p: next(fps))

    outcome, next_url = ig_stories_auto.wait_for_story_advance(
        page,
        current_url="https://www.instagram.com/stories/example_user/",
        prev_fingerprint=(
            "2026-11-30T07:05:03.000Z",
            "blob:https://www.instagram.com/1",
        ),
        return_url_norm="https://www.instagram.com/",
        timeout_s=2.0,
        poll_s=0.01,
    )
    assert outcome == "next"
    assert next_url == "https://www.instagram.com/stories/example_user/"


def test_wait_for_story_advance_detects_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakePage:
        url = "https://www.instagram.com/"

    monkeypatch.setattr(ig_stories_auto, "read_story_fingerprint", lambda _p: ("", ""))
    outcome, next_url = ig_stories_auto.wait_for_story_advance(
        FakePage(),
        current_url="https://www.instagram.com/stories/example_user/",
        prev_fingerprint=("2026-11-30T07:05:03.000Z", "blob:a"),
        return_url_norm="https://www.instagram.com/",
        timeout_s=1.0,
        poll_s=0.01,
    )
    assert outcome == "exited"
    assert next_url == "https://www.instagram.com/"


def test_pause_and_resume_story_idempotent_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = {"playback": "playing"}
    events: list[str] = []

    def fake_state(_page: Any) -> str:
        return state["playback"]

    def fake_click(_page: Any, label: str) -> bool:
        events.append(f"click:{label}")
        if label == "Pause":
            state["playback"] = "paused"
            return True
        if label == "Play":
            # Simulate SVG click failing to resume so Space fallback is exercised.
            return True
        return False

    def fake_space(_page: Any) -> None:
        events.append("space")
        state["playback"] = "playing" if state["playback"] == "paused" else "paused"

    monkeypatch.setattr(ig_stories_auto, "read_story_playback_state", fake_state)
    monkeypatch.setattr(ig_stories_auto, "_click_visible_svg_control", fake_click)
    monkeypatch.setattr(
        ig_stories_auto, "_click_visible_svg_control_js", lambda _p, _l: False
    )
    monkeypatch.setattr(ig_stories_auto, "press_space", fake_space)
    monkeypatch.setattr(
        ig_stories_auto,
        "_wait_for_playback_state",
        lambda _p, expected, **_kw: state["playback"] == expected,
    )

    assert ig_stories_auto.pause_story(object()) is True
    assert state["playback"] == "paused"
    # Second pause is a no-op because already paused
    assert ig_stories_auto.pause_story(object()) is True
    assert events == ["click:Pause"]

    # Resume tries Play click first, sees still paused, then falls back to Space
    assert ig_stories_auto.resume_story(object()) is True
    assert state["playback"] == "playing"
    assert events == ["click:Pause", "click:Play", "space"]
    # Second resume is a no-op because already playing
    assert ig_stories_auto.resume_story(object()) is True
    assert events == ["click:Pause", "click:Play", "space"]


@pytest.mark.parametrize("module", [ig_posts_auto, ig_reels_auto])
def test_checkpoint_save_load_and_clear(tmp_path: Path, module: Any) -> None:
    cp_path = module.checkpoint_path_for(tmp_path, "Example.User")
    assert module.load_checkpoint(cp_path) is None

    payload = {
        "version": 1,
        "username": "Example.User",
        "status": "paused",
        "completed_codes": ["A1", "B2"],
        "failed_codes": ["F3"],
    }
    module.save_checkpoint(cp_path, payload)
    loaded = module.load_checkpoint(cp_path)
    assert loaded is not None
    assert loaded["completed_codes"] == ["A1", "B2"]
    assert loaded["failed_codes"] == ["F3"]

    module.clear_checkpoint(cp_path)
    assert module.load_checkpoint(cp_path) is None


@pytest.mark.parametrize("module", [ig_posts_auto, ig_reels_auto])
def test_classify_resumed_tile_handles_new_shifted_and_retry(module: Any) -> None:
    # Grid after pause: NEW1 was posted, shifting A..F; F is now first in row 3,
    # followed by G and H; F_BAD failed previously and should retry.
    visible = ["NEW1", "A", "B", "C", "F_BAD", "D", "E", "F", "G", "H"]
    resumed = {"A", "B", "C", "D", "E", "F"}
    prev_failed = {"F_BAD"}

    tag, passed = module.classify_resumed_tile(
        "NEW1", visible, resumed, prev_failed, False
    )
    assert (tag, passed) == ("NEW", False)

    tag, passed = module.classify_resumed_tile(
        "F_BAD", visible, resumed, prev_failed, False
    )
    assert (tag, passed) == ("RETRY", False)

    tag, passed = module.classify_resumed_tile(
        "G", visible, resumed, prev_failed, False
    )
    assert (tag, passed) == ("", True)

    tag, passed = module.classify_resumed_tile("H", visible, resumed, prev_failed, True)
    assert (tag, passed) == ("", True)


def test_write_posts_summary_cumulative_resume_markers(tmp_path: Path) -> None:
    summary_file = tmp_path / "summary.txt"
    ig_posts_auto.write_posts_summary(
        summary_file,
        status="running",
        username="demo",
        profile_url="https://www.instagram.com/demo/",
        rows_completed=2,
        saved_posts=3,
        total_saved_media=4,
        total_expected_media=4,
        warnings_count=0,
        errors_count=0,
        mismatches_count=0,
        records=[
            {
                "row": 1,
                "col": 1,
                "url": "https://www.instagram.com/p/A/",
                "status": "ok",
                "saved": 1,
                "expected": 1,
                "mismatch": False,
                "detail": "",
            },
            {
                "kind": "resume_marker",
                "resumed_at": "2026-12-01 12:30:00",
                "skipped_count": 1,
            },
            {
                "row": 2,
                "col": 1,
                "url": "https://www.instagram.com/p/NEW1/",
                "status": "ok",
                "tag": "NEW",
                "saved": 2,
                "expected": 2,
                "mismatch": False,
                "detail": "",
            },
            {
                "row": 2,
                "col": 2,
                "url": "https://www.instagram.com/p/BAD1/",
                "status": "ok",
                "tag": "RETRY",
                "saved": 1,
                "expected": 1,
                "mismatch": False,
                "detail": "",
            },
        ],
        resumed_history=[
            {"resumed_at": "2026-12-01 12:30:00", "skipped_count": 1},
        ],
        new_posts_count=1,
    )
    text = summary_file.read_text(encoding="utf-8")
    assert "Resumed at: 2026-12-01 12:30:00" in text
    assert "1 new post(s) found" in text
    assert (
        "--- Resumed at 2026-12-01 12:30:00 (skipped 1 previously downloaded) ---"
        in text
    )
    assert "[ok] [NEW]" in text
    assert "[ok] [RETRY]" in text


@pytest.mark.parametrize("module", [ig_posts_auto, ig_reels_auto])
def test_sleep_interruptible_stops_on_pause_check(module: Any) -> None:
    assert module.sleep_interruptible(30.0, stop_check=lambda: True) is True
    assert module.sleep_interruptible(0.0, stop_check=lambda: False) is False


def test_ig_auto_shows_checkpoint_banner_and_fresh_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("URL", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")
    state_dir = tmp_path / ".state"
    ig_posts_auto.save_checkpoint(
        ig_posts_auto.checkpoint_path_for(state_dir, "demo_user"),
        {
            "version": 1,
            "kind": "posts",
            "username": "demo_user",
            "url": "https://www.instagram.com/demo_user/",
            "status": "paused",
            "updated_at": "2026-12-01T12:20:00+08:00",
            "completed_codes": ["A", "B", "C"],
            "failed_codes": ["D"],
        },
    )

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(
            initial_url="https://www.instagram.com/demo_user/",
            env_file=empty_env,
            state_dir=state_dir,
        )
        async with app.run_test() as pilot:
            await pilot.pause()
            banner = app.query_one("#checkpoint-info")
            fresh_cb = app.query_one("#fresh-cb")
            assert not banner.has_class("hidden")
            assert not fresh_cb.has_class("hidden")

            # Switching to another profile without a checkpoint hides the banner
            app.query_one(
                "#url-input", Input
            ).value = "https://www.instagram.com/other_user/"
            await pilot.pause()
            assert banner.has_class("hidden")
            assert fresh_cb.has_class("hidden")

    asyncio.run(scenario())

    cmd_fresh = ig_auto.build_child_command(
        ig_auto.ACTIONS["posts"],
        url="https://www.instagram.com/demo_user/",
        env_file=empty_env,
        verbose=True,
        dry_run=False,
        fresh=True,
    )
    assert "--fresh" in cmd_fresh

    cmd_stories = ig_auto.build_child_command(
        ig_auto.ACTIONS["stories"],
        url="https://www.instagram.com/",
        env_file=empty_env,
        verbose=False,
        dry_run=False,
        fresh=True,
    )
    assert "--fresh" not in cmd_stories


@pytest.mark.parametrize(
    "module",
    [ig_posts_auto, ig_reels_auto, ig_stories_auto, ig_highlights_auto],
)
def test_close_launched_chrome_terminates_and_escalates(
    module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals_sent: list[tuple[int, int]] = []

    def fake_killpg(pgid: int, sig: int) -> None:
        signals_sent.append((pgid, sig))

    monkeypatch.setattr(os, "killpg", fake_killpg)

    # None or already-exited process is a no-op
    module.close_launched_chrome(None)
    assert signals_sent == []

    class ExitedProc:
        pid = 111

        def poll(self) -> int:
            return 0

    module.close_launched_chrome(ExitedProc())
    assert signals_sent == []

    # Running process that ignores SIGTERM gets escalated to SIGKILL
    class StubbornProc:
        pid = 222
        wait_calls = 0

        def poll(self) -> None:
            return None

        def wait(self, timeout: float = 0.0) -> int:
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired(cmd="chrome", timeout=timeout)
            return -9

    module.close_launched_chrome(StubbornProc())
    assert signals_sent == [(222, signal.SIGTERM), (222, signal.SIGKILL)]


def test_ig_auto_terminate_child_group_kills_entire_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("URL", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(initial_url="", env_file=empty_env)
        # Spawn a parent + child in a new session; parent ignores SIGINT so
        # SIGTERM escalation is exercised too.
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            (
                "import signal, subprocess, sys, time; "
                "signal.signal(signal.SIGINT, signal.SIG_IGN); "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                "time.sleep(60)"
            ),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        app.proc = proc
        app.proc_pgid = proc.pid
        pgid = proc.pid
        await asyncio.sleep(0.25)
        assert app._pgid_alive(pgid)

        await app._terminate_child_group(graceful_timeout=0.3)
        assert not app._pgid_alive(pgid)
        assert proc.returncode is not None

    asyncio.run(scenario())


def test_is_story_ad_label_and_advance_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert ig_stories_auto.is_story_ad_label("Ad")
    assert ig_stories_auto.is_story_ad_label("  sponsored  ")
    assert not ig_stories_auto.is_story_ad_label("Address")
    assert not ig_stories_auto.is_story_ad_label("14h")
    assert not ig_stories_auto.is_story_ad_label("")

    events: list[str] = []

    class FakeKeyboard:
        def press(self, key: str) -> None:
            events.append(f"key:{key}")

    class FakePage:
        keyboard = FakeKeyboard()

    monkeypatch.setattr(
        ig_stories_auto, "_click_visible_svg_control", lambda _p, _l: False
    )
    monkeypatch.setattr(
        ig_stories_auto, "_click_visible_svg_control_js", lambda _p, _l: False
    )
    monkeypatch.setattr(
        ig_stories_auto, "blur_active_element", lambda _p: events.append("blur")
    )

    ig_stories_auto.advance_to_next_story(FakePage())
    assert events == ["blur", "key:ArrowRight"]


def test_is_story_ad_waits_for_header_sync_after_ad_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Reproduce the exact race: page.url already switched to silver_chae_526,
    # while the DOM still renders the previous advertiser's ("lightsbyfgi") Ad
    # header for two polls before React mounts silver_chae_526 + <time>.
    class FakePage:
        url = "https://www.instagram.com/stories/silver_chae_526/4042411557316929241/"

    states = iter(
        [
            ig_stories_auto.StoryHeaderState("lightsbyfgi", True, False),
            ig_stories_auto.StoryHeaderState("lightsbyfgi", True, False),
            ig_stories_auto.StoryHeaderState("silver_chae_526", False, True),
        ]
    )
    monkeypatch.setattr(
        ig_stories_auto, "read_story_header_state", lambda _p: next(states)
    )
    monkeypatch.setattr(ig_stories_auto.time, "sleep", lambda _s: None)

    assert ig_stories_auto.is_story_ad(FakePage()) is False


def test_is_story_ad_detects_synced_ad_and_rejects_mismatched_stale_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pure header checks
    stale = ig_stories_auto.StoryHeaderState("lightsbyfgi", True, False)
    assert not ig_stories_auto.is_header_ad(stale, "silver_chae_526")
    assert ig_stories_auto.is_header_ad(stale, "lightsbyfgi")

    # Real story with a <time> is never an ad even if some label matched
    with_time = ig_stories_auto.StoryHeaderState("silver_chae_526", True, True)
    assert not ig_stories_auto.is_header_ad(with_time, "silver_chae_526")

    # Synced ad slide returns True
    class AdPage:
        url = "https://www.instagram.com/stories/lightsbyfgi/4036433208667209602/"

    monkeypatch.setattr(
        ig_stories_auto,
        "read_story_header_state",
        lambda _p: ig_stories_auto.StoryHeaderState("lightsbyfgi", True, False),
    )
    assert ig_stories_auto.is_story_ad(AdPage()) is True


@pytest.mark.parametrize(
    "module",
    [ig_posts_auto, ig_reels_auto, ig_stories_auto, ig_highlights_auto],
)
def test_restore_default_download_behavior(module: Any) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class FakeCdpSession:
        def send(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            calls.append((method, params))
            return {}

    class FakeBrowser:
        def new_browser_cdp_session(self) -> FakeCdpSession:
            return FakeCdpSession()

    cdp = module.restore_default_download_behavior(FakeBrowser())
    assert isinstance(cdp, FakeCdpSession)
    assert calls == [("Browser.setDownloadBehavior", {"behavior": "default"})]
    assert "restore_default_download_behavior(" in inspect.getsource(
        module.run_automation
    )
