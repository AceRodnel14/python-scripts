import os
import subprocess
import sys
from pathlib import Path

import pytest

from media_metadata.v2.convert_jpg_to_webp import copy_webp

ROOT = Path(__file__).resolve().parents[1] / "media_metadata" / "v2"


@pytest.fixture
def fake_exiftool(tmp_path: Path) -> Path:
    program = tmp_path / "exiftool.py"
    program.write_text(
        """
import os
import sys
if "-json" in sys.argv:
    print(os.environ.get("EXIF_FIXTURE_READ", '[{}]'))
    sys.exit(0)
if os.environ.get("EXIF_FIXTURE_FAIL"):
    print("fixture refused to write", file=sys.stderr)
    sys.exit(2)
print("1 image files updated")
"""
    )
    if os.name == "nt":
        launcher = tmp_path / "exiftool.cmd"
        launcher.write_text(f'@"{sys.executable}" "{program}" %*\n')
    else:
        launcher = tmp_path / "exiftool"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{program}" "$@"\n')
        launcher.chmod(0o700)
    return launcher


@pytest.mark.parametrize("script", ["update_by_folder.py", "update_by_prefix.py"])
@pytest.mark.parametrize("failure", [False, True])
def test_exiftool_write_status(
    script: str,
    failure: bool,
    fake_exiftool: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media = tmp_path / "media"
    dated = media / "260101"
    dated.mkdir(parents=True)
    (dated / "260101_sample.jpg").write_bytes(b"fixture")
    directory = media if script == "update_by_folder.py" else dated
    if failure:
        monkeypatch.setenv("EXIF_FIXTURE_FAIL", "1")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / script),
            "--dir",
            str(directory),
            "--exiftool",
            str(fake_exiftool),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == int(failure), result.stderr
    assert f"Updated: {int(not failure)}" in result.stdout
    assert f"Errors: {int(failure)}" in result.stdout
    if failure:
        assert "fixture refused to write" in result.stderr


def test_prefix_skips_existing_timestamp(
    fake_exiftool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "260101_sample.jpg").touch()
    monkeypatch.setenv(
        "EXIF_FIXTURE_READ", '[{"DateTimeOriginal":"2026:01:01 00:00:00"}]'
    )
    monkeypatch.setenv("EXIF_FIXTURE_FAIL", "1")
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "update_by_prefix.py"),
            "--dir",
            str(tmp_path),
            "--exiftool",
            str(fake_exiftool),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0
    assert "Already correct: 1" in result.stdout


def test_converter_preserves_existing_destination(tmp_path: Path) -> None:
    changed = tmp_path / "changed"
    processed = tmp_path / "processed"
    changed.mkdir()
    processed.mkdir()
    source = tmp_path / "photo.jpg"
    target = changed / "photo.webp"
    source.write_bytes(b"source")
    target.write_bytes(b"existing")

    with pytest.raises(FileExistsError):
        copy_webp(source, changed, processed)
    assert source.read_bytes() == b"source"
    assert target.read_bytes() == b"existing"
    assert not list(processed.iterdir())
