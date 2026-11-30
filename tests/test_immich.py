import json
import sys
from io import BytesIO
from pathlib import Path
from urllib.error import URLError

import pytest

from immich_tools import create_subdirs_for_albums as albums


def set_args(monkeypatch: pytest.MonkeyPatch, base: Path, *flags: str) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "create_subdirs_for_albums.py",
            "--dir",
            str(base),
            "--url",
            "https://example.invalid/albums",
            *flags,
        ],
    )


def test_dry_run_missing_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = tmp_path / "albums"
    monkeypatch.setattr(
        albums, "urlopen", lambda *args, **kwargs: BytesIO(b'[{"albumName":"Sample"}]')
    )
    set_args(monkeypatch, base, "--dry-run")
    assert albums.main() == 0
    assert not base.exists()


@pytest.mark.parametrize("failed_fetch", [True, False])
def test_failed_response_leaves_existing_folders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failed_fetch: bool
) -> None:
    keep = tmp_path / "empty"
    keep.mkdir()

    def response(*args: object, **kwargs: object) -> BytesIO:
        if failed_fetch:
            raise URLError("offline")
        return BytesIO(b'[{"albumName": ".."}]')

    monkeypatch.setattr(albums, "urlopen", response)
    set_args(monkeypatch, tmp_path)
    assert albums.main() == 1
    assert keep.is_dir()


def test_album_plan_reuses_desired_folders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    keep, remove, filled = (tmp_path / name for name in ["keep", "remove", "filled"])
    for folder in (keep, remove, filled):
        folder.mkdir()
    (filled / "photo").touch()
    payload = json.dumps([{"albumName": "keep"}, {"albumName": "new"}]).encode()
    monkeypatch.setattr(albums, "urlopen", lambda *args, **kwargs: BytesIO(payload))
    set_args(monkeypatch, tmp_path)
    assert albums.main() == 0
    inode = keep.stat().st_ino
    assert albums.main() == 0
    assert keep.stat().st_ino == inode
    assert (tmp_path / "new").is_dir()
    assert not remove.exists()
    assert (filled / "photo").is_file()
