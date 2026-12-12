from pathlib import Path

import pytest

from jellyfin_tools import create_folders, move_subtitles


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("zootopiablablabla.en.srt", "zootopiablablabla"),
        ("zootopiablablabla.srt", "zootopiablablabla"),
        ("zootopiablablabla.SRT", "zootopiablablabla"),
        ("Movie.2025.eng.srt", "Movie.2025"),
        ("Movie.2025.en-US.forced.srt", "Movie.2025"),
        ("Movie.2025.default.zh-Hans.srt", "Movie.2025"),
        ("Movie.2025.English.sdh.srt", "Movie.2025"),
        ("Movie.2025.pt_BR.hi.cc.srt", "Movie.2025"),
        ("Movie.2025.1080p.WEB.AAC.srt", "Movie.2025.1080p.WEB.AAC"),
        ("Movie.2025.1080p.WEB.AAC.en.srt", "Movie.2025.1080p.WEB.AAC"),
        ("en.srt", "en"),
    ],
)
def test_extract_media_search_name(filename: str, expected: str) -> None:
    assert move_subtitles.extract_media_search_name(Path(filename)) == expected


def test_dry_run_reports_planned_moves_without_modifying_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sub_dir = tmp_path / "subs"
    media_dir = tmp_path / "media"
    movie_dir = media_dir / "Movies" / "Zootopia (2016)"
    sub_dir.mkdir()
    movie_dir.mkdir(parents=True)

    srt = sub_dir / "zootopiablablabla.en.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
    video = movie_dir / "ZootopiaBlaBlaBla 2016 1080p Extended Edition.mkv"
    video.write_bytes(b"video")
    # Non-video files with matching name should be ignored.
    (media_dir / "zootopiablablabla.nfo").write_text("info", encoding="utf-8")

    rc = move_subtitles.main(
        ["--sub-dir", str(sub_dir), "--media-dir", str(media_dir), "--dry-run"]
    )
    assert rc == 0
    assert srt.exists()
    assert not (movie_dir / srt.name).exists()

    out = capsys.readouterr().out
    assert "[DRY RUN] Would move (1):" in out
    assert f"- {srt.name}" in out
    assert f"-> {movie_dir}" in out
    assert f"matched: {video.name}" in out
    assert 'search: "zootopiablablabla"' in out
    assert "dry run - no files moved" in out


def test_moves_matched_subtitles_and_skips_unmatched_ambiguous_and_conflicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sub_dir = tmp_path / "subs"
    media_dir = tmp_path / "media"
    sub_dir.mkdir()

    # 1. Substring match in nested subdir + two languages for the same video.
    zootopia_dir = media_dir / "Movies" / "Zootopia"
    zootopia_dir.mkdir(parents=True)
    zootopia_video = zootopia_dir / "zootopiablablabla - Director Cut 4K.mp4"
    zootopia_video.write_bytes(b"mp4")
    srt_en = sub_dir / "zootopiablablabla.en.srt"
    srt_ja = sub_dir / "zootopiablablabla.ja.forced.srt"
    srt_en.write_text("en-sub", encoding="utf-8")
    srt_ja.write_text("ja-sub", encoding="utf-8")

    # 2. Exact stem match beats substring match (S01E01 vs S01E010).
    show_dir = media_dir / "Shows" / "Demo"
    show_dir.mkdir(parents=True)
    (show_dir / "Show.S01E01.mkv").write_bytes(b"ep1")
    (show_dir / "Show.S01E010.mkv").write_bytes(b"ep10")
    srt_ep1 = sub_dir / "Show.S01E01.en.srt"
    srt_ep1.write_text("ep1-sub", encoding="utf-8")

    # 3. Ambiguous substring match across two folders -> skipped.
    (media_dir / "Movies" / "Dune 1").mkdir(parents=True)
    (media_dir / "Movies" / "Dune 2").mkdir(parents=True)
    (media_dir / "Movies" / "Dune 1" / "Dune Part One.mkv").write_bytes(b"d1")
    (media_dir / "Movies" / "Dune 2" / "Dune Part Two.mkv").write_bytes(b"d2")
    srt_ambig = sub_dir / "Dune.en.srt"
    srt_ambig.write_text("ambig-sub", encoding="utf-8")

    # 4. Unmatched subtitle -> skipped.
    srt_unmatched = sub_dir / "NonExistentMovie.en.srt"
    srt_unmatched.write_text("none-sub", encoding="utf-8")

    # 5. Destination conflict -> skipped without overwriting existing subtitle.
    conflict_dir = media_dir / "Movies" / "Arrival"
    conflict_dir.mkdir(parents=True)
    (conflict_dir / "Arrival 2016.mkv").write_bytes(b"arrival")
    existing_dest = conflict_dir / "Arrival.en.srt"
    existing_dest.write_text("keep-existing", encoding="utf-8")
    srt_conflict = sub_dir / "Arrival.en.srt"
    srt_conflict.write_text("new-sub", encoding="utf-8")

    rc = move_subtitles.main(["--sub-dir", str(sub_dir), "--media-dir", str(media_dir)])
    assert rc == 0

    # Moved items
    assert not srt_en.exists()
    assert not srt_ja.exists()
    assert not srt_ep1.exists()
    assert (zootopia_dir / srt_en.name).read_text(encoding="utf-8") == "en-sub"
    assert (zootopia_dir / srt_ja.name).read_text(encoding="utf-8") == "ja-sub"
    assert (show_dir / srt_ep1.name).read_text(encoding="utf-8") == "ep1-sub"

    # Skipped items stayed safely untouched in sub_dir
    assert srt_ambig.exists()
    assert srt_unmatched.exists()
    assert srt_conflict.exists()
    assert existing_dest.read_text(encoding="utf-8") == "keep-existing"

    out = capsys.readouterr().out
    assert "Moved (3):" in out
    assert "Skipped - no matching video (1):" in out
    assert "Skipped - multiple matching videos (1):" in out
    assert "Skipped - destination conflict (1):" in out

    # Re-running is idempotent.
    rc2 = move_subtitles.main(
        ["--sub-dir", str(sub_dir), "--media-dir", str(media_dir)]
    )
    assert rc2 == 0
    assert existing_dest.read_text(encoding="utf-8") == "keep-existing"


def test_missing_directory_returns_nonzero(tmp_path: Path) -> None:
    existing = tmp_path / "exists"
    existing.mkdir()
    missing = tmp_path / "does-not-exist"

    assert (
        move_subtitles.main(["--sub-dir", str(missing), "--media-dir", str(existing)])
        == 1
    )
    assert (
        move_subtitles.main(["--sub-dir", str(existing), "--media-dir", str(missing)])
        == 1
    )


def test_create_folders_library_name_and_discover_unique_folders(
    tmp_path: Path,
) -> None:
    assert create_folders.library_name("chaewon_kim") == "CHAEWON kim"
    assert create_folders.library_name("solo") == "SOLO"
    assert create_folders.library_name("one_two_three") == "ONE two three"

    media = tmp_path / "media"
    media_alt = tmp_path / "media_alt"
    (media / "chaewon_kim").mkdir(parents=True)
    (media / "sakura_miyawaki").mkdir(parents=True)
    (media / "ignore_me.txt").write_text("file", encoding="utf-8")
    (media_alt / "chaewon_kim").mkdir(parents=True)
    (media_alt / "yujin_ahn").mkdir(parents=True)

    targets = create_folders.discover_folders(media, media_alt)
    assert targets == [
        create_folders.FolderTarget(
            name="CHAEWON kim",
            paths=(str(media / "chaewon_kim"), str(media_alt / "chaewon_kim")),
        ),
        create_folders.FolderTarget(
            name="SAKURA miyawaki",
            paths=(str(media / "sakura_miyawaki"),),
        ),
        create_folders.FolderTarget(
            name="YUJIN ahn",
            paths=(str(media_alt / "yujin_ahn"),),
        ),
    ]

    with pytest.raises(ValueError, match="existing absolute directory"):
        create_folders.discover_folders(Path("relative/path"))


def test_create_folders_plan_and_apply_adds_before_removing_stale_paths(
    tmp_path: Path,
) -> None:
    media = tmp_path / "media"
    media_alt = tmp_path / "media_alt"
    (media / "chaewon_kim").mkdir(parents=True)
    (media_alt / "chaewon_kim").mkdir(parents=True)
    (media / "sakura_miyawaki").mkdir(parents=True)
    (media_alt / "yujin_ahn").mkdir(parents=True)

    targets = create_folders.discover_folders(media, media_alt)
    existing = [
        # Existing library has a stale path and is missing media_alt; spelling differs in case.
        {
            "Name": "Chaewon Kim",
            "Locations": [f"{media / 'chaewon_kim'}/", "/old_drive/chaewon_kim/"],
        },
        # Exact match (ignoring trailing slash) -> unchanged.
        {
            "Name": "SAKURA miyawaki",
            "Locations": [f"{media / 'sakura_miyawaki'}/"],
        },
    ]

    actions = create_folders.plan_library_sync(targets, existing)
    assert actions == [
        create_folders.LibrarySyncAction(
            name="Chaewon Kim",
            action="update",
            paths_to_add=(str(media_alt / "chaewon_kim"),),
            paths_to_remove=("/old_drive/chaewon_kim/",),
        ),
        create_folders.LibrarySyncAction(
            name="SAKURA miyawaki",
            action="unchanged",
        ),
        create_folders.LibrarySyncAction(
            name="YUJIN ahn",
            action="create",
            paths_to_add=(str(media_alt / "yujin_ahn"),),
        ),
    ]

    calls: list[tuple[str, object]] = []

    class FakeClient(create_folders.JellyfinClient):
        def __init__(self) -> None:
            super().__init__("http://localhost:8096", "test-token")

        def create_virtual_folder(
            self, name: str, collection_type: str, paths: tuple[str, ...] | list[str]
        ) -> None:
            calls.append(("create", (name, collection_type, tuple(paths))))

        def add_media_path(self, name: str, path: str) -> None:
            calls.append(("add", (name, path)))

        def remove_media_path(self, name: str, path: str) -> None:
            calls.append(("remove", (name, path)))

        def refresh_library(self) -> None:
            calls.append(("refresh", None))

    changes = create_folders.apply_sync_actions(
        FakeClient(), actions, collection_type="movies"
    )
    assert changes == 3
    assert calls == [
        ("add", ("Chaewon Kim", str(media_alt / "chaewon_kim"))),
        ("remove", ("Chaewon Kim", "/old_drive/chaewon_kim/")),
        ("create", ("YUJIN ahn", "movies", (str(media_alt / "yujin_ahn"),))),
        ("refresh", None),
    ]


def test_create_folders_main_reads_dotenv_and_supports_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for key in (
        "JELLYFIN_URL",
        "JELLYFIN_API_KEY",
        "API_KEY",
        "MEDIA_DIR",
        "MEDIA",
        "MEDIA_ALT_DIR",
        "MEDIA_ALT",
        "JELLYFIN_COLLECTION_TYPE",
    ):
        monkeypatch.delenv(key, raising=False)

    media = tmp_path / "media"
    media_alt = tmp_path / "media_alt"
    (media / "chaewon_kim").mkdir(parents=True)
    (media_alt / "chaewon_kim").mkdir(parents=True)
    (media_alt / "yujin_ahn").mkdir(parents=True)

    env_file = tmp_path / ".env"
    env_file.write_text(
        f"JELLYFIN_URL=http://localhost:8096\n"
        f"JELLYFIN_API_KEY=dummy-key\n"
        f"MEDIA_DIR={media}\n"
        f"MEDIA_ALT_DIR={media_alt}\n",
        encoding="utf-8",
    )

    requests_made: list[tuple[str, str, dict[str, str] | None, object]] = []

    def fake_request(
        self: create_folders.JellyfinClient,
        method: str,
        endpoint: str,
        *,
        params: dict[str, str] | None = None,
        body: object = None,
    ) -> object:
        requests_made.append((method, endpoint, dict(params) if params else None, body))
        if method == "GET" and endpoint == "/Library/VirtualFolders":
            return [
                {
                    "Name": "CHAEWON kim",
                    "Locations": [str(media / "chaewon_kim"), "/stale/chaewon_kim"],
                }
            ]
        return None

    monkeypatch.setattr(create_folders.JellyfinClient, "request", fake_request)

    # Dry run only sends GET /Library/VirtualFolders and prints planned changes.
    rc_dry = create_folders.main(["--env-file", str(env_file), "--dry-run"])
    assert rc_dry == 0
    assert len(requests_made) == 1
    assert requests_made[0][:2] == ("GET", "/Library/VirtualFolders")
    dry_out = capsys.readouterr().out
    assert "[DRY RUN] Would create (1):" in dry_out
    assert "- YUJIN ahn" in dry_out
    assert "[DRY RUN] Would update paths (1):" in dry_out
    assert f"+ {media_alt / 'chaewon_kim'}" in dry_out
    assert "- /stale/chaewon_kim" in dry_out

    # Real run creates YUJIN ahn, adds alt path, removes stale path, and triggers refresh.
    requests_made.clear()
    rc_real = create_folders.main(["--env-file", str(env_file)])
    assert rc_real == 0
    assert [(m, ep) for m, ep, _, _ in requests_made] == [
        ("GET", "/Library/VirtualFolders"),
        ("POST", "/Library/VirtualFolders/Paths"),
        ("DELETE", "/Library/VirtualFolders/Paths"),
        ("POST", "/Library/VirtualFolders"),
        ("POST", "/Library/Refresh"),
    ]
    real_out = capsys.readouterr().out
    assert "Created (1):" in real_out
    assert "Updated paths (1):" in real_out
    assert "library scan triggered" in real_out

    # Missing required settings returns non-zero without hitting Jellyfin.
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")
    assert create_folders.main(["--env-file", str(empty_env)]) == 1
