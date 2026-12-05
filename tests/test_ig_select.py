import asyncio
import json
from pathlib import Path

import pytest
from textual.widgets import Button, Input, TextArea

from chrome_extension_media_downloader import ig_select, ig_select_auto


def test_parse_post_url_canonicalizes_posts_and_reels() -> None:
    p = ig_select_auto.parse_post_url(
        "https://www.instagram.com/example_user/p/ABC123xyz/?img_index=2"
    )
    assert p is not None
    assert p.code == "ABC123xyz"
    assert p.kind == "p"
    assert p.url == "https://www.instagram.com/p/ABC123xyz/"

    r = ig_select_auto.parse_post_url(
        "https://www.instagram.com/example_user/reel/DEF456uvw/"
    )
    assert r is not None
    assert r.code == "DEF456uvw"
    assert r.kind == "reel"
    assert r.url == "https://www.instagram.com/reel/DEF456uvw/"

    assert ig_select_auto.parse_post_url("# comment line") is None
    assert ig_select_auto.parse_post_url("https://example.com/p/ABC123/") is None
    assert (
        ig_select_auto.parse_post_url("https://www.instagram.com/example_user/") is None
    )


def test_json_list_add_toggle_clear_and_reset(tmp_path: Path) -> None:
    list_file = tmp_path / "example_user.json"

    added, dupes, invalid, doc = ig_select_auto.add_urls_to_list_file(
        list_file,
        (
            "https://www.instagram.com/example_user/p/AAA111/\n"
            "https://www.instagram.com/example_user/reel/BBB222/\n"
            "https://www.instagram.com/p/AAA111/\n"
            "not-a-valid-url\n"
        ),
    )
    assert added == 2
    assert dupes == 1
    assert invalid == ["not-a-valid-url"]
    assert [it["code"] for it in doc["items"]] == ["AAA111", "BBB222"]
    assert [it["url"] for it in doc["items"]] == [
        "https://www.instagram.com/p/AAA111/",
        "https://www.instagram.com/reel/BBB222/",
    ]

    # Toggling an existing pending item removes it.
    was_added, items = ig_select_auto.toggle_url_in_list_file(
        list_file, "https://www.instagram.com/p/AAA111/"
    )
    assert was_added is False
    assert [it.code for it in items] == ["BBB222"]

    # Mark BBB222 completed, then clear pending — completed entry is preserved.
    saved_doc = ig_select_auto.load_list_doc(list_file)
    saved_doc["items"][0]["status"] = "completed"
    ig_select_auto.save_list_doc(list_file, saved_doc)
    ig_select_auto.toggle_url_in_list_file(
        list_file, "https://www.instagram.com/p/CCC333/"
    )
    remaining = ig_select_auto.clear_pending_in_list_file(list_file)
    assert [(it.code, it.status) for it in remaining] == [("BBB222", "completed")]

    # Clicking a completed item in Chrome re-queues it as pending.
    was_added, items = ig_select_auto.toggle_url_in_list_file(
        list_file, "https://www.instagram.com/reel/BBB222/"
    )
    assert was_added is True
    assert [(it.code, it.status) for it in items] == [("BBB222", "pending")]

    # Resetting progress marks all items pending again.
    saved_doc = ig_select_auto.load_list_doc(list_file)
    saved_doc["items"][0]["status"] = "completed"
    ig_select_auto.save_list_doc(list_file, saved_doc)
    reset_doc = ig_select_auto.reset_list_progress(list_file)
    assert [it["status"] for it in reset_doc["items"]] == ["pending"]


def test_chunk_items_splits_into_batches_of_five() -> None:
    items = [
        ig_select_auto.SelectedPost(
            code=f"C{i}", kind="p", url=f"https://www.instagram.com/p/C{i}/"
        )
        for i in range(12)
    ]
    batches = ig_select_auto.chunk_items(items, batch_size=5)
    assert [len(b) for b in batches] == [5, 5, 2]

    with pytest.raises(ValueError):
        ig_select_auto.chunk_items(items, batch_size=0)


def test_resolve_cdp_port_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IG_CDP_PORT", raising=False)
    monkeypatch.delenv("CDP_PORT", raising=False)
    assert ig_select_auto.resolve_cdp_port(None) == 9225
    assert ig_select_auto.resolve_cdp_port(9222) == 9222

    # Legacy CDP_PORT fallback still works when IG_CDP_PORT is unset.
    monkeypatch.setenv("CDP_PORT", "9228")
    assert ig_select_auto.resolve_cdp_port(None) == 9228

    # IG_CDP_PORT takes precedence over CDP_PORT; CLI overrides both.
    monkeypatch.setenv("IG_CDP_PORT", "9229")
    assert ig_select_auto.resolve_cdp_port(None) == 9229
    assert ig_select_auto.resolve_cdp_port(9226) == 9226

    with pytest.raises(ValueError):
        ig_select_auto.resolve_cdp_port(70000)


def test_all_ig_workers_respect_ig_cdp_port(monkeypatch: pytest.MonkeyPatch) -> None:
    from chrome_extension_media_downloader import (
        ig_highlights_auto,
        ig_posts_auto,
        ig_reels_auto,
        ig_stories_auto,
    )

    monkeypatch.delenv("IG_CDP_PORT", raising=False)
    monkeypatch.delenv("CDP_PORT", raising=False)
    for mod in (ig_posts_auto, ig_reels_auto, ig_stories_auto, ig_highlights_auto):
        assert mod.resolve_cdp_port(None) == 9222

    monkeypatch.setenv("IG_CDP_PORT", "9225")
    for mod in (ig_posts_auto, ig_reels_auto, ig_stories_auto, ig_highlights_auto):
        assert mod.resolve_cdp_port(None) == 9225
        assert mod.resolve_cdp_port(9230) == 9230


def test_ig_select_tui_manual_add_json_and_port_editing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IG_URL", raising=False)
    monkeypatch.delenv("URL", raising=False)
    monkeypatch.delenv("IG_CDP_PORT", raising=False)
    monkeypatch.delenv("CDP_PORT", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("IG_CDP_PORT=9225\n", encoding="utf-8")
    lists_dir = tmp_path / "lists"

    async def scenario() -> None:
        app = ig_select.IgSelectApp(
            env_file=env_file,
            lists_dir=lists_dir,
        )
        async with app.run_test(size=(100, 45)) as pilot:
            list_input = app.query_one("#list-input", Input)
            port_input = app.query_one("#port-input", Input)
            manual_area = app.query_one("#manual-add-input", TextArea)
            select_btn = app.query_one("#select-btn", Button)
            dl_btn = app.query_one("#download-btn", Button)

            assert port_input.value == "9225"
            assert not select_btn.disabled
            assert dl_btn.disabled

            # Pasting user-scoped post/reel URLs auto-infers lists/example_user.json and saves JSON!
            manual_area.text = (
                "https://www.instagram.com/example_user/p/AAA111/\n"
                "https://www.instagram.com/example_user/reel/BBB222/\n"
            )
            await pilot.click("#manual-add-btn")
            await pilot.pause()

            expected_json = lists_dir / "example_user.json"
            assert list_input.value == str(expected_json)
            assert expected_json.is_file()
            saved = json.loads(expected_json.read_text(encoding="utf-8"))
            assert [it["code"] for it in saved["items"]] == ["AAA111", "BBB222"]
            assert [it["kind"] for it in saved["items"]] == ["p", "reel"]
            assert [it["status"] for it in saved["items"]] == ["pending", "pending"]
            assert manual_area.text == ""
            assert not dl_btn.disabled

            # Editing port to invalid disables actions; editing to 9222 re-enables.
            port_input.value = "notaport"
            await pilot.pause()
            assert select_btn.disabled
            assert dl_btn.disabled

            port_input.value = "9222"
            await pilot.pause()
            assert not select_btn.disabled
            assert not dl_btn.disabled

            # Progress banner & Start fresh appear when an item is marked completed.
            saved["items"][0]["status"] = "completed"
            expected_json.write_text(json.dumps(saved), encoding="utf-8")
            app._refresh_setup_state()
            await pilot.pause()
            assert not app.query_one("#checkpoint-info").has_class("hidden")
            assert not app.query_one("#fresh-cb").has_class("hidden")

    asyncio.run(scenario())


def test_build_worker_command_includes_port_and_batch_size(tmp_path: Path) -> None:
    ctrl = tmp_path / "control.json"
    cmd = ig_select.build_worker_command(
        mode="select-and-download",
        url="https://www.instagram.com/example_user/",
        list_file=tmp_path / "example_user.json",
        cdp_port=9225,
        batch_size=5,
        env_file=tmp_path / ".env",
        verbose=True,
        dry_run=True,
        fresh=True,
        control_file=ctrl,
    )
    assert "--mode" in cmd and "select-and-download" in cmd
    assert "--cdp-port" in cmd and "9225" in cmd
    assert "--batch-size" in cmd and "5" in cmd
    assert "--control-file" in cmd and str(ctrl) in cmd
    assert "--verbose" in cmd
    assert "--dry-run" in cmd
    assert "--fresh" in cmd


def test_control_file_round_trip(tmp_path: Path) -> None:
    ctrl = tmp_path / "control.json"
    assert ig_select_auto.read_control_action(ctrl) == ""

    ig_select.write_control_action(ctrl, "start_download")
    assert ctrl.is_file()
    assert ig_select_auto.read_control_action(ctrl) == "start_download"
    assert not ctrl.exists()

    ig_select.write_control_action(ctrl, "pause")
    assert ig_select_auto.read_control_action(ctrl) == "pause"
    assert not ctrl.exists()
