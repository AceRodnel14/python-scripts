"""Profile discovery order, completion evidence and navigation regressions."""

import sys
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from chrome_extension_media_downloader import ig_posts_auto, ig_reels_auto, profile_scan
from chrome_extension_media_downloader import twitter_posts_auto as x


@pytest.mark.parametrize(
    "worker,kind", [(ig_posts_auto, "posts"), (ig_reels_auto, "reels")]
)
@pytest.mark.parametrize(
    ("mode", "needs_detail"),
    [("as-you-go", False), ("as-you-go", True), ("full-first", False)],
)
def test_ig_discovery_and_retry(
    worker, kind, mode, needs_detail, monkeypatch, tmp_path
):
    events = []
    listing, detail, existing = (MagicMock() for _ in range(3))

    def track_navigation(tab):
        def navigate(url, **kwargs):
            events.append(url)
            tab.url = url
            return SimpleNamespace(status=200)

        tab.goto.side_effect = navigate
        tab.is_closed.return_value = False

    for tab in (listing, detail):
        track_navigation(tab)
    context = MagicMock(pages=[existing])
    context.new_page.side_effect = [listing, detail] if needs_detail else [listing]
    browser = MagicMock(contexts=[context])
    playwright = MagicMock()
    playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(
            Error=RuntimeError, TimeoutError=TimeoutError, sync_playwright=playwright
        ),
    )
    for name in (
        "load_dotenv",
        "close_launched_chrome",
        "install_toast_observer",
        "read_page_error",
        "restore_default_download_behavior",
        "send_discord",
    ):
        monkeypatch.setattr(worker, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "ensure_chrome", lambda *args: ("local", None))
    monkeypatch.setattr(
        worker,
        "verify_media_downloader_extension",
        lambda *args, **kwargs: (True, "Ready"),
    )
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: None)
    route = "p" if kind == "posts" else "reel"
    first, second = [
        profile_scan.GridTile(code, f"/{route}/{code}/", 0, 0, 120, 120, True)
        for code in ("A", "B")
    ]
    loaded = [first]
    reader = "read_visible_tiles" if kind == "posts" else "read_visible_reel_tiles"
    monkeypatch.setattr(worker, reader, lambda page: list(loaded))

    def scroll(page, seen, *, wait_s=8):
        assert wait_s == (24 if mode == "full-first" else 8)
        assert page is listing
        events.append("scroll")
        if second.code in seen:
            return []
        loaded[:] = [second]
        return [second]

    monkeypatch.setattr(worker, "scroll_for_more_tiles", scroll)

    def click_grid(page, tile):
        assert page is listing
        if needs_detail:
            return False
        events.append(f"download {tile.code}")
        return True

    def click_permalink(page, expected_code):
        assert page is (detail if needs_detail else listing)
        events.append(f"download {expected_code}")
        return True

    monkeypatch.setattr(worker, "click_tile_download", click_grid)
    monkeypatch.setattr(worker, "click_post_page_download", click_permalink)
    monkeypatch.setattr(
        worker, "read_toast", lambda page: worker.ToastState("unknown", "", seq=0)
    )
    results = iter(
        (
            ("Saved file. Date set.", 2),
            ("Saved file. Date set.", 1),
            ("Saved 2 of 2 files.", 2),
        )
    )

    def toast(page, **kwargs):
        assert page is (detail if needs_detail else listing)
        text, expected = next(results)
        return worker.classify_toast(text), expected

    monkeypatch.setattr(worker, "wait_for_download_toast", toast)
    args = worker.build_parser().parse_args(
        [
            "--url",
            "https://www.instagram.com/demo/",
            "--scan-mode",
            mode,
            "--state-dir",
            str(tmp_path),
            "--summary-file",
            str(tmp_path / "summary.txt"),
            "--item-delay-min",
            "0",
            "--item-delay-max",
            "0",
            "--delay-min",
            "0",
            "--delay-max",
            "0",
        ]
    )
    assert worker.run_automation(args) == 1
    path = worker.checkpoint_path_for(tmp_path, "demo")
    assert path.with_suffix(".txt").read_text().splitlines() == [first.url, second.url]
    assert worker.load_checkpoint(path)["completed_codes"] == ["B"]
    assert worker.load_checkpoint(path)["failed_codes"] == ["A"]
    if mode == "full-first":
        assert events[1:] == [
            "scroll",
            "scroll",
            "about:blank",
            first.url,
            "download A",
            second.url,
            "download B",
        ]
    elif needs_detail:
        assert events[1:] == [
            first.url,
            "download A",
            "scroll",
            second.url,
            "download B",
            "scroll",
        ]
        assert listing.goto.call_count == 1
        assert context.new_page.call_count == 2
        detail.close.assert_called_once()
    else:
        assert events[1:] == ["download A", "scroll", "download B", "scroll"]
        detail.close.assert_not_called()
    listing.close.assert_called_once()
    existing.close.assert_not_called()

    events.clear()
    loaded[:] = [first]
    context.new_page.side_effect = [listing, detail] if needs_detail else [listing]
    assert worker.run_automation(args) == 0
    assert [event for event in events if event.startswith("download")] == ["download A"]
    saved = worker.load_checkpoint(path)
    assert saved["completed_codes"] == ["A", "B"] and saved["failed_codes"] == []
    assert saved["total_saved_media"] == saved["total_expected_media"] == 3
    assert path.with_suffix(".txt").read_text().splitlines() == [first.url, second.url]


def test_legacy_partial_reopens_and_pause_prevents_replay():
    data = profile_scan.repair_legacy_checkpoint(
        {
            "completed_codes": ["A", "B"],
            "records": [
                {"url": "/p/A/", "saved": 1, "expected": 3, "status": "warning"},
                {"url": "/p/B/", "saved": 1, "expected": 1, "status": "warning"},
            ],
        }
    )
    assert data["completed_codes"] == ["B"] and data["failed_codes"] == ["A"]
    reset = MagicMock()
    assert (
        list(profile_scan.sequence(iter(["A"]), "full-first", reset, lambda: True))
        == []
    )
    reset.assert_not_called()


def test_x_mixed_post_uses_detail_and_resumes_after_file_limit(tmp_path, monkeypatch):
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api", SimpleNamespace(Error=RuntimeError)
    )
    listing = MagicMock(url="https://x.com/demo")
    detail = MagicMock()
    url = f"{listing.url}/status/123"
    items = [
        x.Attachment(index, kind, f"{url}/{kind}/{index + 1}")
        for index, kind in enumerate(("photo", "photo", "video"))
    ]
    monkeypatch.setattr(x, "scan_button", MagicMock())
    monkeypatch.setattr(x, "resolved_attachments", lambda *args: items)
    navigate = MagicMock()
    monkeypatch.setattr(x, "open_target", navigate)
    monkeypatch.setattr(
        x, "click_download", lambda *args: x.DownloadResult(1, 1, "Saved file.")
    )
    state = x.Checkpoint(tmp_path / "checkpoint.json", {})
    for limit in (1, None):
        x.download_post(
            listing,
            x.PostTarget(url, kind="photo"),
            Namespace(timeout=1, login_timeout=1, limit=limit),
            x.RunProgress(url),
            state,
            lambda: False,
            attachment=None,
            detail_tab=lambda: detail,
        )
        state = x.read_checkpoint(state.path)
        assert state.is_complete("123", "photo") == (limit is None)
        assert not state.is_complete("123", "video")
        assert not state.is_complete("123", None)
    assert [call.args[:2] for call in navigate.call_args_list] == [
        (detail, items[0].url),
        (detail, items[1].url),
    ]
    listing.goto.assert_not_called()


@pytest.mark.parametrize("mode", ["full-first", "as-you-go"])
def test_x_profile_sequence_keeps_mode_inventories(mode, tmp_path, monkeypatch):
    events = []
    listing = MagicMock()
    listing.goto.side_effect = lambda url: events.append(url)

    first_detail, replacement, existing = (MagicMock() for _ in range(3))
    for tab in (listing, first_detail, replacement):
        tab.is_closed.return_value = False
        tab.close.side_effect = lambda tab=tab: setattr(
            tab.is_closed, "return_value", True
        )
    context = MagicMock(pages=[existing])
    context.new_page.side_effect = [listing, first_detail, replacement]
    playwright = MagicMock()
    chromium = playwright.return_value.__enter__.return_value.chromium
    chromium.connect_over_cdp.return_value.contexts = [context]
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(sync_playwright=playwright, Error=RuntimeError),
    )
    monkeypatch.setattr(
        x.media_downloader, "ensure_chrome", lambda *args: ("local", None)
    )
    monkeypatch.setattr(
        x.media_downloader, "restore_default_download_behavior", MagicMock()
    )
    verify = MagicMock(return_value=(True, "Ready"))
    monkeypatch.setattr(x, "verify_media_downloader_extension", verify)
    (tmp_path / "manifest.json").write_text("{}")
    profile = "https://x.com/demo"
    post = f"{profile}/status/123"

    def discover(*args):
        for kind in ("photo", "video"):
            events.append(f"scan {kind}")
            yield x.PostTarget(post, kind=kind)

    monkeypatch.setattr(x, "profile_posts", discover)

    def download(page, target, *args, detail_tab, **kwargs):
        assert page is listing and (detail_tab is not None) == (mode == "as-you-go")
        events.append(f"download {target.kind}")
        if detail_tab is not None:
            if target.kind == "photo":
                assert detail_tab() is first_detail
                assert detail_tab() is first_detail
                first_detail.close()
            else:
                assert detail_tab() is replacement

    monkeypatch.setattr(x, "download_post", download)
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
        scan_mode=mode,
        scan_source="media",
        media_type="both",
        include_reposts=False,
        pacing=x.DownloadPacing(5, 0, 0, 0, 0),
        max_posts=None,
        limit=None,
        webhook_url=None,
    )
    assert x.run(args, lambda: False) == 0
    verify.assert_called_once_with(context, tmp_path, reload_extension=False)
    listing.close.assert_called_once()
    existing.close.assert_not_called()
    if mode == "full-first":
        assert context.new_page.call_count == 1
        assert events == [
            "scan photo",
            "scan video",
            "about:blank",
            "download photo",
            "download video",
        ]
    else:
        assert context.new_page.call_count == 3
        first_detail.close.assert_called_once()
        replacement.close.assert_called_once()
        assert events == [
            "scan photo",
            "download photo",
            "scan video",
            "download video",
        ]
    assert (tmp_path / "x_posts_demo.txt").read_text().splitlines() == [post]


def test_grid_keeps_a_row_together_across_lazy_load(tmp_path):
    def tile(code, top, left):
        return profile_scan.GridTile(code, f"/p/{code}/", top, left, 120, 120, True)

    tiles = [tile("A", 0, 0), tile("B", 0, 130), tile("C", 130, 0), tile("D", 130, 130)]
    batches = iter(([tiles[3]], []))
    rows = profile_scan.grid_rows(
        tiles[:3],
        lambda seen: next(batches),
        ig_posts_auto.group_tiles_into_rows,
        profile_scan.LinkInventory(tmp_path / "links.txt"),
        set(),
        lambda: False,
    )
    assert [[item.code for item in row] for row, _ in rows] == [["A", "B"], ["C", "D"]]


def test_rebatch_rows_splits_merges_and_respects_pause():
    def tile(code):
        return profile_scan.GridTile(code, f"/p/{code}/", 0, 0, 120, 120, True)

    source = [
        ([tile("A"), tile("B"), tile("C")], ["A", "B", "C"]),
        ([tile("D"), tile("E"), tile("F")], ["D", "E", "F"]),
        ([tile("G")], ["G"]),
    ]

    # None preserves original visual rows verbatim.
    passthrough = list(profile_scan.rebatch_rows(iter(source), None))
    assert [[item.code for item in row] for row, _ in passthrough] == [
        ["A", "B", "C"],
        ["D", "E", "F"],
        ["G"],
    ]

    # Smaller batch size splits visual rows.
    split = list(profile_scan.rebatch_rows(iter(source), 2))
    assert [[item.code for item in row] for row, _ in split] == [
        ["A", "B"],
        ["C", "D"],
        ["E", "F"],
        ["G"],
    ]
    assert split[1][1] == ["A", "B", "C", "D", "E", "F"]

    # Larger batch size merges visual rows.
    merged = list(profile_scan.rebatch_rows(iter(source), 5))
    assert [[item.code for item in row] for row, _ in merged] == [
        ["A", "B", "C", "D", "E"],
        ["F", "G"],
    ]

    # Pause stops cleanly after the first yielded batch.
    paused = {"flag": False}
    yielded = []
    for batch, _ in profile_scan.rebatch_rows(
        iter(source), 2, paused=lambda: paused["flag"]
    ):
        yielded.append([item.code for item in batch])
        paused["flag"] = True
    assert yielded == [["A", "B"]]

    with pytest.raises(ValueError, match="--batch-size"):
        list(profile_scan.rebatch_rows(iter(source), 0))


def test_link_inventory_compacts_duplicates_and_migrates_legacy_files(tmp_path):
    # Compacts existing file with exact duplicates, blank lines, and /p/ vs /reel/ same shortcode.
    ig_txt = tmp_path / "ig_posts_demo.txt"
    ig_txt.write_text(
        "\n".join(
            [
                "https://www.instagram.com/p/AAA/",
                "",
                "https://www.instagram.com/reel/AAA/",
                "https://www.instagram.com/reel/BBB/",
                "https://www.instagram.com/p/AAA/",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    inv = profile_scan.LinkInventory(ig_txt)
    inv.remember(
        [
            "https://www.instagram.com/p/BBB/",
            "https://www.instagram.com/p/CCC/",
        ]
    )
    assert ig_txt.read_text(encoding="utf-8").splitlines() == [
        "https://www.instagram.com/p/AAA/",
        "https://www.instagram.com/reel/BBB/",
        "https://www.instagram.com/p/CCC/",
    ]

    # Migrates split legacy X files and deduplicates by numeric status ID across handle casing.
    legacy_photo = tmp_path / "x_demo_media_photo.txt"
    legacy_video = tmp_path / "x_demo_media_video.txt"
    legacy_photo.write_text(
        "https://x.com/Demo/status/101\nhttps://x.com/Demo/status/102\n",
        encoding="utf-8",
    )
    legacy_video.write_text(
        "https://x.com/demo/status/102\nhttps://x.com/demo/status/103\n",
        encoding="utf-8",
    )
    unified = tmp_path / "x_posts_demo.txt"
    x_inv = profile_scan.LinkInventory(
        unified, legacy_paths=(legacy_photo, legacy_video)
    )
    x_inv.remember(
        ["https://x.com/renamed/status/101", "https://x.com/demo/status/104"]
    )
    assert unified.read_text(encoding="utf-8").splitlines() == [
        "https://x.com/Demo/status/101",
        "https://x.com/Demo/status/102",
        "https://x.com/demo/status/103",
        "https://x.com/demo/status/104",
    ]
