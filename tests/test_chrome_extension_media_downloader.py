import asyncio
import inspect
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Button, Input, RichLog

from chrome_extension_media_downloader import (
    extension_settings,
    ig_auto,
    ig_highlights_auto,
    ig_posts_auto,
    ig_reels_auto,
    ig_stories_auto,
)


def test_ig_auto_default_url_is_empty_input_with_home_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IG_URL", raising=False)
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
    monkeypatch.delenv("IG_URL", raising=False)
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


def test_configure_extension_dates_preserves_other_preferences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = MagicMock()
    monkeypatch.setenv("EXIFTOOL_DIR", "/tools/exiftool")
    original = {
        "exiftoolDir": "/old",
        "exiftoolEnabled": False,
        "preferDescriptionDate": False,
        "filenamePattern": "custom",
    }
    dates = {
        "exiftoolDir": "/tools/exiftool",
        "exiftoolEnabled": True,
        "preferDescriptionDate": True,
    }
    ready = original | dates
    helper = {"ok": True, "version": "13.59"}
    page.evaluate.side_effect = [original, helper, None, ready]

    extension_settings.configure_dates(page, "extension-id")

    calls = page.evaluate.call_args_list
    assert calls[1].args[1] == dates["exiftoolDir"]
    assert calls[2].args[1] == dates
    assert calls[3] == calls[0]

    monkeypatch.delenv("EXIFTOOL_DIR")
    page.reset_mock()
    page.evaluate.side_effect = [ready, helper]
    extension_settings.configure_dates(page, "extension-id")
    assert page.evaluate.call_count == 2
    assert page.evaluate.call_args.args[1] == dates["exiftoolDir"]


@pytest.mark.parametrize(
    ("directory", "expected"),
    [
        ("", "EXIFTOOL_DIR"),
        ("relative/path", "absolute"),
        ("/tools/missing", "helper not installed"),
    ],
)
def test_configure_extension_dates_rejects_unusable_setup(
    directory: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXIFTOOL_DIR", directory)
    page = MagicMock()
    page.evaluate.side_effect = [
        {"exiftoolDir": "", "exiftoolEnabled": False, "preferDescriptionDate": False},
        {"ok": False, "error": "helper not installed"},
    ]
    with pytest.raises(RuntimeError, match=expected):
        extension_settings.configure_dates(page, "extension-id")
    assert page.evaluate.call_count == (2 if directory.startswith("/") else 1)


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


def test_wait_for_story_advance_with_recovery_tries_next_before_stuck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[tuple[str, float | None]] = []
    outcomes = iter(
        [
            ("timeout", "https://www.instagram.com/stories/u/1/"),
            ("next", "https://www.instagram.com/stories/u/2/"),
        ]
    )

    def fake_wait(
        _page: Any,
        _cur: str,
        _fp: tuple[str, str],
        _ret: str | None,
        *,
        timeout_s: float,
    ) -> tuple[str, str]:
        events.append(("wait", timeout_s))
        return next(outcomes)

    monkeypatch.setattr(ig_stories_auto, "wait_for_story_advance", fake_wait)
    monkeypatch.setattr(
        ig_stories_auto,
        "advance_to_next_story",
        lambda _p: events.append(("advance", None)),
    )

    outcome, next_url, recovered = ig_stories_auto.wait_for_story_advance_with_recovery(
        object(),
        "https://www.instagram.com/stories/u/1/",
        ("ts1", "src1"),
        "https://www.instagram.com/",
        stuck_timeout_s=300.0,
    )
    assert outcome == "next"
    assert next_url == "https://www.instagram.com/stories/u/2/"
    assert recovered is True
    assert events == [("wait", 300.0), ("advance", None), ("wait", 3.0)]

    # Still timed out after Next/ArrowRight + 3s -> confirmed stuck
    stuck_events: list[tuple[str, float | None]] = []

    def fake_stuck_wait(
        _page: Any,
        _cur: str,
        _fp: tuple[str, str],
        _ret: str | None,
        *,
        timeout_s: float,
    ) -> tuple[str, str]:
        stuck_events.append(("wait", timeout_s))
        return "timeout", "https://www.instagram.com/stories/u/1/"

    monkeypatch.setattr(ig_stories_auto, "wait_for_story_advance", fake_stuck_wait)
    monkeypatch.setattr(
        ig_stories_auto,
        "advance_to_next_story",
        lambda _p: stuck_events.append(("advance", None)),
    )
    outcome2, _, recovered2 = ig_stories_auto.wait_for_story_advance_with_recovery(
        object(),
        "https://www.instagram.com/stories/u/1/",
        ("ts1", "src1"),
        "https://www.instagram.com/",
        stuck_timeout_s=300.0,
    )
    assert outcome2 == "timeout"
    assert recovered2 is False
    assert stuck_events == [("wait", 300.0), ("advance", None), ("wait", 3.0)]


def test_pause_story_on_entry_catches_unknown_mount_and_autoplay_flip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePage:
        url = "https://www.instagram.com/stories/u/1/"

    # Case 1: Controls mount after brief 'unknown', then pause_story is called.
    states1 = iter(["unknown", "unknown", "playing"])
    paused_calls: list[str] = []
    monkeypatch.setattr(
        ig_stories_auto, "read_story_playback_state", lambda _p: next(states1)
    )
    monkeypatch.setattr(
        ig_stories_auto,
        "pause_story",
        lambda _p: paused_calls.append("pause") or True,
    )
    monkeypatch.setattr(ig_stories_auto.time, "sleep", lambda _s: None)
    assert (
        ig_stories_auto.pause_story_on_entry(
            FakePage(), controls_wait_s=1.0, recheck_s=0.1, poll_s=0.01
        )
        is True
    )
    assert paused_calls == ["pause"]

    # Case 2: Initially 'paused' (stale Play icon after ArrowRight), flips to 'playing'
    # during recheck_s -> pauses again immediately.
    states2 = iter(["paused", "playing"])
    paused_calls.clear()
    monkeypatch.setattr(
        ig_stories_auto, "read_story_playback_state", lambda _p: next(states2)
    )
    assert (
        ig_stories_auto.pause_story_on_entry(
            FakePage(), controls_wait_s=1.0, recheck_s=0.25, poll_s=0.01
        )
        is True
    )
    assert paused_calls == ["pause"]

    # Case 3: Stays 'paused' after recheck -> no extra pause click needed.
    states3 = iter(["paused", "paused"])
    paused_calls.clear()
    monkeypatch.setattr(
        ig_stories_auto, "read_story_playback_state", lambda _p: next(states3)
    )
    assert (
        ig_stories_auto.pause_story_on_entry(
            FakePage(), controls_wait_s=1.0, recheck_s=0.25, poll_s=0.01
        )
        is True
    )
    assert paused_calls == []


def test_wait_for_story_advance_throttles_dom_fingerprint_while_polling_url_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePage:
        def __init__(self) -> None:
            self.ticks = 0

        @property
        def url(self) -> str:
            self.ticks += 1
            if self.ticks >= 3:
                return "https://www.instagram.com/stories/u/2/"
            return "https://www.instagram.com/stories/u/1/"

    fp_calls = 0

    def fake_fp(_page: Any) -> tuple[str, str]:
        nonlocal fp_calls
        fp_calls += 1
        return ("ts1", "src1")

    monkeypatch.setattr(ig_stories_auto, "read_story_fingerprint", fake_fp)
    outcome, next_url = ig_stories_auto.wait_for_story_advance(
        FakePage(),
        current_url="https://www.instagram.com/stories/u/1/",
        prev_fingerprint=("ts1", "src1"),
        return_url_norm="https://www.instagram.com/",
        timeout_s=2.0,
        poll_s=0.05,
        fingerprint_poll_s=0.35,
    )
    assert outcome == "next"
    assert next_url == "https://www.instagram.com/stories/u/2/"
    # 3 URL ticks happened in ~0.10s, so DOM fingerprint was only read once.
    assert fp_calls == 1


def test_pause_story_never_toggles_space_when_unknown_or_already_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        ig_stories_auto, "press_space", lambda _p: events.append("space")
    )
    monkeypatch.setattr(
        ig_stories_auto,
        "_click_visible_svg_control",
        lambda _p, lbl: events.append(f"click:{lbl}") or False,
    )
    monkeypatch.setattr(
        ig_stories_auto,
        "_click_visible_svg_control_js",
        lambda _p, lbl: events.append(f"js:{lbl}") or False,
    )

    # Unknown playback state: must not blindly press Space.
    monkeypatch.setattr(
        ig_stories_auto, "read_story_playback_state", lambda _p: "unknown"
    )
    assert ig_stories_auto.pause_story(object()) is False
    assert ig_stories_auto.resume_story(object()) is False
    assert events == []

    # Click succeeds late (becomes 'paused' on recheck): must NOT fall through to Space!
    states = iter(["playing", "paused"])
    monkeypatch.setattr(
        ig_stories_auto, "read_story_playback_state", lambda _p: next(states)
    )
    monkeypatch.setattr(
        ig_stories_auto, "_wait_for_playback_state", lambda _p, _exp, **_kw: False
    )
    assert ig_stories_auto.pause_story(object()) is True
    assert events == ["click:Pause"]


def test_settle_while_paused_repauses_autoplay_and_wait_exits_on_closed_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePage:
        url = "https://www.instagram.com/stories/u/1/"

        def __init__(self, closed: bool = False) -> None:
            self._closed = closed

        def is_closed(self) -> bool:
            return self._closed

    # Auto-play happens mid-settle -> pause_story is called; Play button stays untouched otherwise.
    states = iter(["paused", "playing", "paused"])
    pause_calls: list[str] = []
    monkeypatch.setattr(
        ig_stories_auto, "read_story_playback_state", lambda _p: next(states, "paused")
    )
    monkeypatch.setattr(
        ig_stories_auto, "pause_story", lambda _p: pause_calls.append("pause") or True
    )
    assert (
        ig_stories_auto.settle_while_paused(
            FakePage(),
            "https://www.instagram.com/stories/u/1/",
            duration_s=0.05,
            poll_s=0.02,
        )
        is True
    )
    assert pause_calls == ["pause"]

    # Closed Chrome tab raises immediately instead of waiting until stuck_timeout.
    with pytest.raises(RuntimeError, match="closed"):
        ig_stories_auto.wait_for_story_advance(
            FakePage(closed=True),
            current_url="https://www.instagram.com/stories/u/1/",
            prev_fingerprint=("ts1", "src1"),
            return_url_norm="https://www.instagram.com/",
            timeout_s=300.0,
        )


def test_wait_for_download_complete_keeps_story_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePage:
        url = "https://www.instagram.com/stories/u/1/"

    toasts = iter(
        [
            ig_stories_auto.ToastState("progress", "Downloading 1 file..."),
            ig_stories_auto.ToastState("progress", "Downloading 1 file..."),
            ig_stories_auto.ToastState("date_set", "Saved file. Date set."),
        ]
    )
    # Tick 1: Play button shown (paused) -> untouched; Tick 2: Pause button shown (playing) -> pause_story called.
    playback = iter(["paused", "playing"])
    pause_calls: list[str] = []

    monkeypatch.setattr(ig_stories_auto, "read_toast", lambda _p: next(toasts))
    monkeypatch.setattr(
        ig_stories_auto,
        "read_story_playback_state",
        lambda _p: next(playback, "paused"),
    )
    monkeypatch.setattr(
        ig_stories_auto, "pause_story", lambda _p: pause_calls.append("pause") or True
    )
    monkeypatch.setattr(ig_stories_auto.time, "sleep", lambda _s: None)

    toast, expected = ig_stories_auto.wait_for_download_complete(
        FakePage(),
        prev_toast_text="",
        timeout_s=5.0,
        poll_s=0.01,
        keep_paused=True,
    )
    assert toast is not None and toast.kind == "date_set"
    assert expected == 1
    assert pause_calls == ["pause"]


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
    monkeypatch.delenv("IG_URL", raising=False)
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
    monkeypatch.delenv("IG_URL", raising=False)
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


def test_skip_story_ad_checks_the_result_of_keyboard_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    url = "https://www.instagram.com/stories/demo/123/"

    class Page:
        class keyboard:
            @staticmethod
            def press(key: str) -> None:
                events.append(key)

    results = iter(["timeout", "next"])

    def wait_for_advance(page, current_url, fingerprint, return_url, *, timeout_s):
        assert current_url == url
        assert fingerprint == ("", "ad-media")
        assert timeout_s == 10
        outcome = next(results)
        events.append(outcome)
        return outcome, url

    monkeypatch.setattr(
        ig_stories_auto, "read_story_fingerprint", lambda _: ("", "ad-media")
    )
    monkeypatch.setattr(
        ig_stories_auto, "advance_to_next_story", lambda _: events.append("next button")
    )
    monkeypatch.setattr(ig_stories_auto, "blur_active_element", lambda _: None)
    monkeypatch.setattr(ig_stories_auto, "wait_for_story_advance", wait_for_advance)

    assert ig_stories_auto.skip_story_ad(Page(), url, None) == "next"
    assert events == ["next button", "timeout", "ArrowRight", "next"]


@pytest.mark.parametrize(
    ("detected_ad", "current_media", "message", "expected"),
    [
        (
            True,
            "original",
            "Stories/highlights query failed: this story or highlight has no files Instagram will return.",
            True,
        ),
        (
            True,
            "another",
            "Stories/highlights query failed: this story or highlight has no files Instagram will return.",
            False,
        ),
        (
            False,
            "original",
            "Stories/highlights query failed: this story or highlight has no files Instagram will return.",
            False,
        ),
        (True, "original", "Failed to connect to Instagram.", False),
    ],
)
def test_no_files_recheck_requires_ad_on_attempted_slide(
    detected_ad: bool,
    current_media: str,
    message: str,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Page:
        url = "https://www.instagram.com/stories/demo/"

    page = Page()
    monkeypatch.setattr(ig_stories_auto, "is_story_ad", lambda _: detected_ad)
    monkeypatch.setattr(
        ig_stories_auto, "read_story_fingerprint", lambda _: ("", current_media)
    )
    toast = ig_stories_auto.classify_toast(message)
    assert (
        ig_stories_auto.is_confirmed_ad_after_download_error(
            page, toast, page.url, ("", "original")
        )
        is expected
    )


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


def test_ig_auto_live_tail_auto_scrolls_and_respects_manual_scroll_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IG_URL", raising=False)
    monkeypatch.delenv("URL", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")
    monkeypatch.setattr(ig_auto, "SCRIPT_DIR", tmp_path)

    log_file = tmp_path / ig_auto.ACTIONS["posts"].log_name
    summary_file = tmp_path / ig_auto.ACTIONS["posts"].summary_name

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(initial_url="", env_file=empty_env)
        async with app.run_test(size=(120, 24)) as pilot:
            app.query_one("#setup-view").add_class("hidden")
            app.query_one("#run-view").remove_class("hidden")
            app.active_action = ig_auto.ACTIONS["posts"]
            app.active_verbose = True
            app._pre_run_log_mtime = 0.0
            app._pre_run_summary_mtime = 0.0
            app.log_offset = 0
            app.last_summary_text = ""

            # First batch of lines exceeds the viewport; both panes should auto-scroll to end.
            log_file.write_text(
                "\n".join(f"log line {i}" for i in range(1, 60)) + "\n",
                encoding="utf-8",
            )
            summary_file.write_text(
                "\n".join(f"summary line {i}" for i in range(1, 60)) + "\n",
                encoding="utf-8",
            )
            app._poll_run()
            await pilot.pause()
            await pilot.pause()

            log_stream = app.query_one("#log-stream", RichLog)
            summary_scroll = app.query_one("#summary-scroll", VerticalScroll)
            assert log_stream.max_scroll_y > 0
            assert summary_scroll.max_scroll_y > 0
            assert ig_auto.is_at_scroll_end(log_stream)
            assert ig_auto.is_at_scroll_end(summary_scroll)

            # Scroll both panes back to the top; further updates must NOT yank them down.
            log_stream.scroll_home(animate=False)
            summary_scroll.scroll_home(animate=False)
            await pilot.pause()
            assert not ig_auto.is_at_scroll_end(log_stream)
            assert not ig_auto.is_at_scroll_end(summary_scroll)

            with log_file.open("a", encoding="utf-8") as fh:
                fh.write("log line 60\nlog line 61\n")
            summary_file.write_text(
                summary_file.read_text(encoding="utf-8")
                + "summary line 60\nsummary line 61\n",
                encoding="utf-8",
            )
            app._poll_run()
            await pilot.pause()
            await pilot.pause()

            assert log_stream.scroll_y == 0
            assert summary_scroll.scroll_y == 0

            # Scrolling back to the bottom resumes live-tail auto-scrolling.
            log_stream.scroll_end(animate=False)
            summary_scroll.scroll_end(animate=False)
            await pilot.pause()

            with log_file.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(f"log line {i}" for i in range(62, 80)) + "\n")
            summary_file.write_text(
                summary_file.read_text(encoding="utf-8")
                + "\n".join(f"summary line {i}" for i in range(62, 80))
                + "\n",
                encoding="utf-8",
            )
            app._poll_run()
            await pilot.pause()
            await pilot.pause()

            assert ig_auto.is_at_scroll_end(log_stream)
            assert ig_auto.is_at_scroll_end(summary_scroll)

    asyncio.run(scenario())


def test_posts_and_reels_summary_include_human_readable_statistics(
    tmp_path: Path,
) -> None:
    posts_summary = tmp_path / "posts_summary.txt"
    ig_posts_auto.write_posts_summary(
        posts_summary,
        status="paused",
        username="demo_user",
        profile_url="https://www.instagram.com/demo_user/",
        rows_completed=23,
        saved_posts=112,
        total_saved_media=485,
        total_expected_media=485,
        warnings_count=1,
        errors_count=0,
        mismatches_count=0,
        records=[],
        note="Paused after row 23 (112 completed post(s) saved to checkpoint).",
        elapsed_seconds=11970,
    )
    posts_text = posts_summary.read_text(encoding="utf-8")
    assert "Summary:" in posts_text
    assert "Status: paused (elapsed: 3h 19m 30s)" in posts_text
    assert (
        "Downloaded: 112 posts, 485 media files (expected 485 — MATCH) across 23 rows"
        in posts_text
    )
    assert "Issues: 1 warning, 0 errors, 0 mismatches" in posts_text
    assert "Note: Paused after row 23" in posts_text

    reels_summary = tmp_path / "reels_summary.txt"
    ig_reels_auto.write_reels_summary(
        reels_summary,
        status="interrupted",
        username="demo_user",
        reels_url="https://www.instagram.com/demo_user/reels/",
        rows_completed=1,
        saved_reels=1,
        total_saved_media=1,
        total_expected_media=1,
        warnings_count=0,
        errors_count=0,
        mismatches_count=0,
        records=[],
        note="Terminated by signal (SIGTERM).",
        elapsed_seconds=42,
    )
    reels_text = reels_summary.read_text(encoding="utf-8")
    assert "Status: interrupted (elapsed: 42s)" in reels_text
    assert (
        "Downloaded: 1 reel, 1 media file (expected 1 — MATCH) across 1 row"
        in reels_text
    )
    assert "Note: Terminated by signal (SIGTERM)." in reels_text


def test_stories_and_highlights_summary_include_per_user_and_per_highlight_stats(
    tmp_path: Path,
) -> None:
    stories_summary = tmp_path / "stories_summary.txt"
    ig_stories_auto.write_story_summary(
        stories_summary,
        status="interrupted",
        target_url="https://www.instagram.com/",
        stories_by_user={
            "alice": [
                {
                    "url": "https://www.instagram.com/stories/alice/1/",
                    "status": "ok",
                    "saved": 1,
                    "expected": 1,
                    "mismatch": False,
                    "detail": "",
                },
                {
                    "url": "https://www.instagram.com/stories/alice/2/",
                    "status": "ok",
                    "saved": 2,
                    "expected": 2,
                    "mismatch": False,
                    "detail": "",
                },
            ],
            "bob": [
                {
                    "url": "https://www.instagram.com/stories/bob/1/",
                    "status": "ok",
                    "saved": 1,
                    "expected": 1,
                    "mismatch": False,
                    "detail": "",
                },
                {
                    "url": "https://www.instagram.com/stories/bob/2/",
                    "status": "error",
                    "saved": 0,
                    "expected": 1,
                    "mismatch": True,
                    "detail": "failed",
                },
            ],
        },
        total_stories=3,
        total_saved_media=4,
        total_expected_media=5,
        warnings_count=0,
        errors_count=1,
        mismatches_count=1,
        note="Interrupted by user (Ctrl+C).",
        skipped_ads=2,
        elapsed_seconds=125,
    )
    stories_text = stories_summary.read_text(encoding="utf-8")
    assert "Summary:" in stories_text
    assert "Status: interrupted (elapsed: 2m 05s)" in stories_text
    assert (
        "Downloaded: 3 stories across 2 users, 4 media files (expected 5 — MISMATCH)"
        in stories_text
    )
    assert "Skipped ads: 2" in stories_text
    assert "Per user:" in stories_text
    assert "- @alice: 2 stories, 3 media files" in stories_text
    assert "- @bob: 1 story, 1 media file, 1 failed" in stories_text
    assert "Issues: 0 warnings, 1 error, 1 mismatch" in stories_text
    assert "Note: Interrupted by user (Ctrl+C)." in stories_text

    hl_summary = tmp_path / "highlights_summary.txt"
    ig_highlights_auto.write_highlights_summary(
        hl_summary,
        status="completed",
        target_url="https://www.instagram.com/demo_user/",
        highlights_completed=1,
        total_highlights=1,
        total_slides=2,
        total_saved_media=2,
        total_expected_media=2,
        warnings_count=0,
        errors_count=0,
        mismatches_count=0,
        slides_by_highlight={
            "123": {
                "title": "Travel",
                "url": "https://www.instagram.com/stories/highlights/123/",
                "slides": [
                    {
                        "index": 1,
                        "timestamp": "1d",
                        "status": "ok",
                        "saved": 1,
                        "expected": 1,
                        "mismatch": False,
                        "detail": "",
                    },
                    {
                        "index": 2,
                        "timestamp": "1d",
                        "status": "ok",
                        "saved": 1,
                        "expected": 1,
                        "mismatch": False,
                        "detail": "",
                    },
                ],
            }
        },
        elapsed_seconds=65,
    )
    hl_text = hl_summary.read_text(encoding="utf-8")
    assert "Status: completed (elapsed: 1m 05s)" in hl_text
    assert (
        "Downloaded: 1/1 highlight, 2 slides, 2 media files (expected 2 — MATCH)"
        in hl_text
    )
    assert "Per highlight:" in hl_text
    assert "- Travel: 2 slides, 2 media files" in hl_text


@pytest.mark.parametrize(
    "module",
    [ig_posts_auto, ig_reels_auto, ig_stories_auto, ig_highlights_auto],
)
def test_scripts_have_sigterm_and_finally_summary_safeguards(module: Any) -> None:
    src = inspect.getsource(module.run_automation)
    assert "Terminated by signal (SIGTERM)." in src
    assert 'if not summary_state["finalized"]:' in src


def test_ig_auto_pacing_controls_validate_and_pass_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual.widgets import Collapsible

    monkeypatch.delenv("IG_URL", raising=False)
    monkeypatch.delenv("URL", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(
            initial_url="https://www.instagram.com/demo_user/",
            env_file=empty_env,
        )
        async with app.run_test(size=(100, 44)) as pilot:
            pacing = app.query_one("#pacing", Collapsible)
            assert pacing.collapsed
            assert not pacing.has_class("hidden")
            assert app.query_one("#batch-size", Input).value == ""
            assert app.query_one("#item-delay-min", Input).value == "5"
            assert app.query_one("#item-delay-max", Input).value == "30"
            assert app.query_one("#delay-min", Input).value == "5"
            assert app.query_one("#delay-max", Input).value == "10"

            # Invalid item delay range disables Start.
            app.query_one("#item-delay-max", Input).value = "2"
            await pilot.pause()
            assert app.query_one("#start-btn", Button).disabled
            assert not app.query_one("#pacing-error").has_class("hidden")

            # Valid custom pacing re-enables Start.
            app.query_one("#batch-size", Input).value = "5"
            app.query_one("#item-delay-min", Input).value = "1"
            app.query_one("#delay-min", Input).value = "2"
            app.query_one("#delay-max", Input).value = "4"
            await pilot.pause()
            assert not app.query_one("#start-btn", Button).disabled
            assert app.query_one("#pacing-error").has_class("hidden")
            parsed = app._read_pacing()
            assert parsed == ig_auto.DownloadPacing(
                batch_size=5,
                item_delay_min=1,
                item_delay_max=2,
                delay_min=2,
                delay_max=4,
            )

            # Switching to home/stories hides Download pacing.
            app.query_one("#url-input", Input).value = ""
            await pilot.pause()
            assert pacing.has_class("hidden")
            assert not app.query_one("#start-btn", Button).disabled

    asyncio.run(scenario())

    custom = ig_auto.DownloadPacing(
        batch_size=5, item_delay_min=1, item_delay_max=2, delay_min=2, delay_max=4
    )
    cmd_posts = ig_auto.build_child_command(
        ig_auto.ACTIONS["posts"],
        url="https://www.instagram.com/demo_user/",
        env_file=empty_env,
        verbose=True,
        dry_run=False,
        pacing=custom,
    )
    assert "--batch-size" in cmd_posts
    assert cmd_posts[cmd_posts.index("--batch-size") + 1] == "5"
    assert cmd_posts[cmd_posts.index("--item-delay-min") + 1] == "1"
    assert cmd_posts[cmd_posts.index("--item-delay-max") + 1] == "2"
    assert cmd_posts[cmd_posts.index("--delay-min") + 1] == "2"
    assert cmd_posts[cmd_posts.index("--delay-max") + 1] == "4"

    cmd_stories = ig_auto.build_child_command(
        ig_auto.ACTIONS["stories"],
        url="https://www.instagram.com/",
        env_file=empty_env,
        verbose=False,
        dry_run=False,
        pacing=custom,
    )
    assert "--batch-size" not in cmd_stories
    assert "--delay-min" not in cmd_stories


def test_ig_auto_live_tail_stays_at_bottom_across_rapid_wrapped_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IG_URL", raising=False)
    monkeypatch.delenv("URL", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")
    monkeypatch.setattr(ig_auto, "SCRIPT_DIR", tmp_path)

    log_file = tmp_path / ig_auto.ACTIONS["posts"].log_name
    summary_file = tmp_path / ig_auto.ACTIONS["posts"].summary_name

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(initial_url="", env_file=empty_env)
        async with app.run_test(size=(80, 16)) as pilot:
            app.query_one("#setup-view").add_class("hidden")
            app.query_one("#run-view").remove_class("hidden")
            app.active_action = ig_auto.ACTIONS["posts"]
            app.active_verbose = True
            app._pre_run_log_mtime = 0.0
            app._pre_run_summary_mtime = 0.0
            app.log_offset = 0
            app.last_summary_text = ""

            summary_lines: list[str] = []
            for batch in range(6):
                with log_file.open("a", encoding="utf-8") as fh:
                    fh.writelines(
                        f"12:00:0{batch} INFO Saved https://www.instagram.com/p/CODE{batch}{i}/ "
                        + ("x" * 60)
                        + "\n"
                        for i in range(6)
                    )
                summary_lines.extend(
                    f"- Batch {batch + 1}, Post {i + 1}: https://www.instagram.com/p/CODE{batch}{i}/ media: 2/2"
                    for i in range(6)
                )
                summary_file.write_text(
                    "\n".join(summary_lines)
                    + "\n\nSummary:\n  Status: running (elapsed: 5s)\n",
                    encoding="utf-8",
                )
                app._poll_run()

            await pilot.pause()
            await pilot.pause()
            await pilot.pause()

            log_stream = app.query_one("#log-stream", RichLog)
            summary_scroll = app.query_one("#summary-scroll", VerticalScroll)
            assert log_stream.max_scroll_y > 0 and summary_scroll.max_scroll_y > 0
            assert log_stream.scroll_y == log_stream.max_scroll_y
            assert summary_scroll.scroll_y == summary_scroll.max_scroll_y

    asyncio.run(scenario())


def test_ig_posts_and_reels_summary_support_batch_unit(tmp_path: Path) -> None:
    posts_summary = tmp_path / "posts_batch_summary.txt"
    ig_posts_auto.write_posts_summary(
        posts_summary,
        status="completed",
        username="demo",
        profile_url="https://www.instagram.com/demo/",
        rows_completed=2,
        saved_posts=6,
        total_saved_media=6,
        total_expected_media=6,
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
            }
        ],
        batch_unit="batch",
    )
    posts_text = posts_summary.read_text(encoding="utf-8")
    assert "Batches completed: 2" in posts_text
    assert "- Batch 1, Post 1: https://www.instagram.com/p/A/" in posts_text
    assert "across 2 batches" in posts_text

    reels_summary = tmp_path / "reels_batch_summary.txt"
    ig_reels_auto.write_reels_summary(
        reels_summary,
        status="completed",
        username="demo",
        reels_url="https://www.instagram.com/demo/reels/",
        rows_completed=1,
        saved_reels=5,
        total_saved_media=5,
        total_expected_media=5,
        warnings_count=0,
        errors_count=0,
        mismatches_count=0,
        records=[
            {
                "row": 1,
                "col": 1,
                "url": "https://www.instagram.com/reel/R1/",
                "status": "ok",
                "saved": 1,
                "expected": 1,
                "mismatch": False,
                "detail": "",
            }
        ],
        batch_unit="batch",
    )
    reels_text = reels_summary.read_text(encoding="utf-8")
    assert "Batches completed: 1" in reels_text
    assert "- Batch 1, Reel 1: https://www.instagram.com/reel/R1/" in reels_text
    assert "across 1 batch" in reels_text


def test_send_discord_strips_webhook_and_truncates_long_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    captured: dict[str, Any] = {}

    class FakeResp:
        status = 204

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_urlopen(req: Any, timeout: float = 0.0) -> FakeResp:
        captured["url"] = req.full_url
        captured["user_agent"] = req.get_header("User-agent")
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResp()

    monkeypatch.setattr(ig_posts_auto.urllib.request, "urlopen", fake_urlopen)
    long_msg = "x" * 2500
    ok = ig_posts_auto.send_discord(
        "  https://discord.example/hook  ",
        long_msg,
        user_agent="twitter-posts-auto/1.0",
    )
    assert ok is True
    assert captured["url"] == "https://discord.example/hook"
    assert captured["user_agent"] == "twitter-posts-auto/1.0"
    assert len(captured["body"]["content"]) == 2000
    assert captured["body"]["content"].endswith("...")


def test_ig_saved_collection_url_detection_normalization_and_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    all_posts_url = "https://www.instagram.com/demo_user/saved/all-posts/"
    named_url = "https://www.instagram.com/demo_user/saved/my-list/123456789/"

    # ig_posts_auto parsing & normalization
    assert ig_posts_auto.extract_saved_target(all_posts_url) == (
        "demo_user",
        "all-posts",
    )
    assert ig_posts_auto.extract_saved_target(named_url) == (
        "demo_user",
        "my-list/123456789",
    )
    assert ig_posts_auto.extract_target_info(all_posts_url) == (
        "demo_user",
        "all-posts",
    )
    assert ig_posts_auto.extract_target_info(
        "https://www.instagram.com/demo_user/"
    ) == (
        "demo_user",
        None,
    )
    assert ig_posts_auto.normalize_profile_url(all_posts_url) == all_posts_url
    assert ig_posts_auto.normalize_profile_url(named_url) == named_url

    # Per-folder saved checkpoints use ig_saved_<folder>, and profile posts/reels share ig_posts_<user>.
    cp_profile = ig_posts_auto.checkpoint_path_for(tmp_path, "demo_user")
    cp_reels = ig_reels_auto.checkpoint_path_for(tmp_path, "demo_user")
    cp_all = ig_posts_auto.checkpoint_path_for(
        tmp_path, "demo_user", saved_key="all-posts"
    )
    cp_named = ig_posts_auto.checkpoint_path_for(
        tmp_path, "demo_user", saved_key="my-list/123456789"
    )
    cp_emoji = ig_posts_auto.checkpoint_path_for(
        tmp_path, "demo_user", saved_key="🎉/123456789"
    )
    assert cp_profile.name == "ig_posts_demo_user.json"
    assert cp_reels == cp_profile
    assert cp_all.name == "ig_saved_all-posts.json"
    assert cp_named.name == "ig_saved_my-list.json"
    assert cp_emoji.name == "ig_saved_123456789.json"

    # Legacy saved_<user>_<key>.json is loaded as fallback until ig_saved_<folder>.json exists.
    legacy_all = tmp_path / "saved_demo_user_all-posts.json"
    ig_posts_auto.save_checkpoint(
        legacy_all,
        {
            "version": 2,
            "kind": "saved",
            "username": "demo_user",
            "url": all_posts_url,
            "status": "paused",
            "completed_codes": ["LEGACY1"],
            "failed_codes": [],
        },
    )
    loaded_legacy_all = ig_auto.inspect_checkpoint(
        "posts", all_posts_url, state_dir=tmp_path
    )
    assert loaded_legacy_all is not None
    assert loaded_legacy_all["completed_codes"] == ["LEGACY1"]
    legacy_all.unlink()

    # Legacy posts_<user>.json and reels_<user>.json merge cleanly into shared profile state.
    ig_posts_auto.save_checkpoint(
        tmp_path / "posts_demo_user.json",
        {
            "version": 2,
            "kind": "posts",
            "username": "demo_user",
            "url": "https://www.instagram.com/demo_user/",
            "status": "completed",
            "completed_codes": ["P1", "R1"],
            "failed_codes": ["R2"],
            "records": [
                {"url": "https://www.instagram.com/p/P1/", "saved": 2, "expected": 2},
                {
                    "url": "https://www.instagram.com/reel/R1/",
                    "saved": 1,
                    "expected": 1,
                },
            ],
        },
    )
    ig_reels_auto.save_checkpoint(
        tmp_path / "reels_demo_user.json",
        {
            "version": 2,
            "kind": "reels",
            "username": "demo_user",
            "url": "https://www.instagram.com/demo_user/reels/",
            "status": "paused",
            "completed_codes": ["R1", "R2"],
            "failed_codes": ["R3"],
            "records": [
                {
                    "url": "https://www.instagram.com/reel/R2/",
                    "saved": 1,
                    "expected": 1,
                },
            ],
        },
    )
    merged_posts = ig_auto.inspect_checkpoint(
        "posts", "https://www.instagram.com/demo_user/", state_dir=tmp_path
    )
    merged_reels = ig_auto.inspect_checkpoint(
        "reels", "https://www.instagram.com/demo_user/reels/", state_dir=tmp_path
    )
    assert merged_posts is not None and merged_reels is not None
    assert merged_posts["completed_codes"] == ["P1", "R1", "R2"]
    assert merged_posts["failed_codes"] == ["R3"]
    assert merged_reels["completed_codes"] == ["P1", "R1", "R2"]

    # ig_auto URL detection & checkpoint banner
    det_all = ig_auto.detect_url_actions(all_posts_url)
    assert det_all.kind == "saved"
    assert det_all.candidates == ("posts",)
    det_named = ig_auto.detect_url_actions(named_url)
    assert det_named.kind == "saved"
    assert det_named.candidates == ("posts",)

    ig_posts_auto.save_checkpoint(
        cp_named,
        {
            "version": 2,
            "kind": "saved",
            "username": "demo_user",
            "url": named_url,
            "status": "paused",
            "completed_codes": ["A1", "B2"],
            "failed_codes": [],
        },
    )
    loaded = ig_auto.inspect_checkpoint("posts", named_url, state_dir=tmp_path)
    assert loaded is not None
    assert loaded["completed_codes"] == ["A1", "B2"]
    assert (
        ig_auto.inspect_checkpoint("posts", all_posts_url, state_dir=tmp_path) is None
    )

    monkeypatch.delenv("IG_URL", raising=False)
    monkeypatch.delenv("URL", raising=False)
    empty_env = tmp_path / ".env"
    empty_env.write_text("URL=\n", encoding="utf-8")

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(
            initial_url=named_url, env_file=empty_env, state_dir=tmp_path
        )
        async with app.run_test(size=(100, 44)) as pilot:
            await pilot.pause()
            assert app.selected_action_key == "posts"
            assert app.query_one("#action-group").has_class("hidden")
            assert not app.query_one("#pacing").has_class("hidden")
            assert not app.query_one("#scan-mode").has_class("hidden")
            assert not app.query_one("#checkpoint-info").has_class("hidden")
            assert not app.query_one("#fresh-cb").has_class("hidden")
            assert not app.query_one("#start-btn", Button).disabled

    asyncio.run(scenario())


def test_update_dotenv_values_preserves_comments_permissions_and_other_keys(
    tmp_path: Path,
) -> None:
    import stat

    from chrome_extension_media_downloader import profile_scan

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Shared config\n"
        "IG_URL=https://www.instagram.com/demo/\n"
        "# IG_DELAY_MIN=99\n"
        "IG_DELAY_MIN=5\n"
        "X_DELAY_MIN=9\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)

    changed = profile_scan.update_dotenv_values(
        env_file,
        {
            "IG_BATCH_SIZE": "4",
            "IG_DELAY_MIN": "3",
        },
    )
    assert changed is True
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert env_file.read_text(encoding="utf-8") == (
        "# Shared config\n"
        "IG_URL=https://www.instagram.com/demo/\n"
        "# IG_DELAY_MIN=99\n"
        "IG_DELAY_MIN=3\n"
        "X_DELAY_MIN=9\n"
        "IG_BATCH_SIZE=4\n"
    )

    # Identical values should be a no-op.
    assert (
        profile_scan.update_dotenv_values(
            env_file, {"IG_BATCH_SIZE": "4", "IG_DELAY_MIN": "3"}
        )
        is False
    )


def test_ig_auto_loads_and_persists_pacing_to_env_on_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chrome_extension_media_downloader import profile_scan

    for key in (
        "IG_URL",
        "URL",
        "IG_BATCH_SIZE",
        "IG_ITEM_DELAY_MIN",
        "IG_ITEM_DELAY_MAX",
        "IG_DELAY_MIN",
        "IG_DELAY_MAX",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# Keep comment\n"
        "IG_URL=https://www.instagram.com/demo_user/\n"
        "IG_BATCH_SIZE=4\n"
        "IG_ITEM_DELAY_MIN=2\n"
        "IG_ITEM_DELAY_MAX=6\n"
        "IG_DELAY_MIN=3\n"
        "IG_DELAY_MAX=7\n"
        "X_DELAY_MIN=9\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ig_auto, "SCRIPT_DIR", tmp_path)

    class FakeProc:
        pid = 99999
        returncode: int | None = 0

        async def wait(self) -> int:
            return 0

    spawned: list[tuple[str, ...]] = []

    async def fake_spawn(*cmd: str, **_kwargs: Any) -> FakeProc:
        spawned.append(cmd)
        return FakeProc()

    monkeypatch.setattr(ig_auto.asyncio, "create_subprocess_exec", fake_spawn)

    write_calls: list[dict[str, str]] = []
    real_update = profile_scan.update_dotenv_values

    def spy_update(path: Path, updates: Any) -> bool:
        write_calls.append(dict(updates))
        return real_update(path, updates)

    monkeypatch.setattr(profile_scan, "update_dotenv_values", spy_update)

    async def scenario() -> None:
        app = ig_auto.IgAutoApp(env_file=env_file, state_dir=tmp_path)
        async with app.run_test(size=(100, 44)) as pilot:
            await pilot.pause()
            # Pre-populated from .env
            assert app.query_one("#batch-size", Input).value == "4"
            assert app.query_one("#item-delay-min", Input).value == "2"
            assert app.query_one("#item-delay-max", Input).value == "6"
            assert app.query_one("#delay-min", Input).value == "3"
            assert app.query_one("#delay-max", Input).value == "7"

            # Starting without editing pacing should not rewrite .env.
            await app._start_selected_run()
            assert write_calls == []
            assert len(spawned) == 1

            # Returning to setup, changing pacing (including blank batch size), and starting persists to .env.
            app.action_new_run()
            app.query_one("#batch-size", Input).value = ""
            app.query_one("#item-delay-min", Input).value = "1"
            app.query_one("#item-delay-max", Input).value = "3"
            app.query_one("#delay-min", Input).value = "2"
            app.query_one("#delay-max", Input).value = "5"
            await pilot.pause()
            await app._start_selected_run()
            assert len(write_calls) == 1
            assert len(spawned) == 2

    asyncio.run(scenario())

    saved = ig_auto.load_dotenv_dict(env_file)
    assert saved["IG_BATCH_SIZE"] == ""
    assert saved["IG_ITEM_DELAY_MIN"] == "1"
    assert saved["IG_ITEM_DELAY_MAX"] == "3"
    assert saved["IG_DELAY_MIN"] == "2"
    assert saved["IG_DELAY_MAX"] == "5"
    assert saved["X_DELAY_MIN"] == "9"
    assert "# Keep comment" in env_file.read_text(encoding="utf-8")

    # Reloading picks up the persisted values; CLI overrides still win.
    reloaded = ig_auto.IgAutoApp(env_file=env_file, state_dir=tmp_path)
    assert reloaded.initial_pacing == ig_auto.DownloadPacing(
        batch_size=None,
        item_delay_min=1,
        item_delay_max=3,
        delay_min=2,
        delay_max=5,
    )
    cli_args = ig_auto.build_parser().parse_args(["--delay-min", "4"])
    overridden = ig_auto.DownloadPacing.from_env(saved, cli_args)
    assert overridden == ig_auto.DownloadPacing(
        batch_size=None,
        item_delay_min=1,
        item_delay_max=3,
        delay_min=4,
        delay_max=5,
    )


@pytest.mark.parametrize("worker", [ig_posts_auto, ig_reels_auto])
def test_ig_workers_load_pacing_from_env_and_respect_cli_override(
    worker: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    from types import SimpleNamespace

    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(
            Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=lambda: None
        ),
    )
    for key in (
        "IG_URL",
        "URL",
        "IG_BATCH_SIZE",
        "IG_ITEM_DELAY_MIN",
        "IG_ITEM_DELAY_MAX",
        "IG_DELAY_MIN",
        "IG_DELAY_MAX",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "IG_URL=https://www.instagram.com/demo_user/\n"
        "IG_DELAY_MIN=12\n"
        "IG_DELAY_MAX=5\n",
        encoding="utf-8",
    )
    # Invalid .env range fails validation in run_automation (returns 2).
    bad_args = worker.build_parser().parse_args(["--env-file", str(env_file)])
    assert worker.run_automation(bad_args) == 2

    # Valid CLI flags override the invalid .env range and get past pacing validation.
    for key in ("IG_URL", "IG_DELAY_MIN", "IG_DELAY_MAX"):
        monkeypatch.delenv(key, raising=False)
    ok_args = worker.build_parser().parse_args(
        ["--env-file", str(env_file), "--delay-min", "2", "--delay-max", "4"]
    )
    # Reaches ensure_chrome (proving pacing validation succeeded) and returns 2 on RuntimeError.
    called: list[bool] = []

    def stop_at_chrome(*_a: Any, **_kw: Any) -> Any:
        called.append(True)
        raise RuntimeError("stop-after-validation")

    monkeypatch.setattr(worker, "ensure_chrome", stop_at_chrome)
    assert worker.run_automation(ok_args) == 2
    assert called == [True]
