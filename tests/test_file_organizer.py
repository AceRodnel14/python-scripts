import errno
import json
import subprocess
import sys
from pathlib import Path

import pytest

from file_organizer import _moves
from file_organizer._moves import move_without_replacing, validate_moves

ROOT = Path(__file__).resolve().parents[1] / "file_organizer"


def run_cli(
    script: str, *args: str, answer: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / script), *args],
        input=answer,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_categorize_rejects_collision_before_any_move(tmp_path: Path) -> None:
    first = tmp_path / "Album_first.txt"
    second = tmp_path / "Album_second.txt"
    first.write_text("first")
    second.write_text("second")
    album = tmp_path / "Album"
    album.mkdir()
    existing = album / second.name
    existing.write_text("prior file")

    result = run_cli(
        "categorize_files.py",
        "--dir",
        str(tmp_path),
        "--separator",
        "_",
        "--move",
        answer="yes\n",
    )

    assert result.returncode == 1
    assert "Destination already exists" in result.stderr
    assert first.read_text() == "first"
    assert second.read_text() == "second"
    assert existing.read_text() == "prior file"
    assert not (album / first.name).exists()


def test_decategorize_detects_duplicate_sources(tmp_path: Path) -> None:
    sources = [tmp_path / directory / "same.txt" for directory in ("one", "two")]
    for source in sources:
        source.parent.mkdir()
        source.write_text(source.parent.name)

    result = run_cli("decategorize_files.py", "--dir", str(tmp_path), answer="yes\n")

    assert result.returncode == 1
    assert not (tmp_path / "same.txt").exists()
    assert [source.read_text() for source in sources] == ["one", "two"]


def test_late_collision_preserves_files(tmp_path: Path) -> None:
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.write_text("source")
    validate_moves([(source, destination)])
    destination.write_text("other process")

    with pytest.raises(FileExistsError):
        move_without_replacing(source, destination)
    assert source.read_text() == "source"
    assert destination.read_text() == "other process"


def test_cross_device_move_stages_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.write_text("source contents")
    real_publish = _moves._publish

    def publish(staged: Path, target: Path) -> None:
        if staged == source:
            raise OSError(errno.EXDEV, "fixture simulates a different filesystem")
        assert staged.read_text() == source.read_text()
        real_publish(staged, target)

    monkeypatch.setattr(_moves, "_publish", publish)
    move_without_replacing(source, destination)
    assert not source.exists()
    assert destination.read_text() == "source contents"


def test_categorize_reports_failed_scan_or_report_and_writes_valid_json(
    tmp_path: Path,
) -> None:
    source = tmp_path / "Album_note.txt"
    source.write_text("example")
    args = ["--dir", str(tmp_path), "--separator", "_"]
    report = tmp_path / "report.json"

    result = run_cli(
        "categorize_files.py",
        *args,
        "--create-json",
        str(report),
        "--detailed",
        "--parallel-scan",
        "--workers",
        "1",
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(report.read_text()) == {
        "separator": "_",
        "matches": [{"name": "Album", "count": 1, "files": [source.name]}],
    }
    failed_write = run_cli(
        "categorize_files.py",
        *args,
        "--create-json",
        str(tmp_path / "missing" / "report.json"),
    )
    failed_scan = run_cli(
        "categorize_files.py", "--dir", str(tmp_path / "missing"), "--separator", "_"
    )
    assert failed_write.returncode == failed_scan.returncode == 1
    assert failed_write.stderr and failed_scan.stderr


def test_decategorize_dry_run_and_rerun(tmp_path: Path) -> None:
    subdir = tmp_path / "album"
    subdir.mkdir()
    source = subdir / "sample.txt"
    source.write_text("contents")

    preview = run_cli("decategorize_files.py", "--dir", str(tmp_path), "--dry-run")
    assert preview.returncode == 0
    assert source.exists()
    assert not (tmp_path / source.name).exists()

    applied = run_cli("decategorize_files.py", "--dir", str(tmp_path), answer="yes\n")
    repeated = run_cli("decategorize_files.py", "--dir", str(tmp_path))
    assert applied.returncode == repeated.returncode == 0
    assert (tmp_path / source.name).read_text() == "contents"
    assert not source.exists()


def test_rename_second_run_is_stable(tmp_path: Path) -> None:
    (tmp_path / "one two three four five-20260101_120000").mkdir()
    expected = tmp_path / "one—two—three—four five"
    args = ["--dir", str(tmp_path)]
    assert run_cli("rename_subdirs.py", *args, "--dry-run").returncode == 0
    assert not expected.exists()
    assert run_cli("rename_subdirs.py", *args).returncode == 0
    assert run_cli("rename_subdirs.py", *args).returncode == 0
    assert list(tmp_path.iterdir()) == [expected]
