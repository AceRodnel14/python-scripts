import asyncio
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
