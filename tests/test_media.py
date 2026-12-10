import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from media_metadata.v2._exiftool import find_exiftool, parse_exif_timestamp
from media_metadata.v2._patterns import (
    load_patterns_with_source,
    parse_filename_timestamp,
)
from media_metadata.v2.check_media_compliance import (
    audit_directories,
    format_audit_entry,
)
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


def test_find_exiftool_reads_dotenv_and_cli_override(
    fake_exiftool: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EXIFTOOL_PATH", raising=False)
    monkeypatch.delenv("EXIFTOOL", raising=False)

    env_dir = tmp_path / "env_case"
    env_dir.mkdir()
    env_file = env_dir / ".env"

    # Direct path in .env
    env_file.write_text(f'EXIFTOOL_PATH="{fake_exiftool}"\n', encoding="utf-8")
    assert Path(find_exiftool(env_file=env_file)).resolve() == fake_exiftool.resolve()

    # Directory containing exiftool in .env
    env_file.write_text(f"EXIFTOOL_PATH={fake_exiftool.parent}\n", encoding="utf-8")
    assert Path(find_exiftool(env_file=env_file)).resolve() == fake_exiftool.resolve()

    # Relative path resolved against .env directory
    rel = os.path.relpath(fake_exiftool, env_dir)
    env_file.write_text(f"EXIFTOOL_PATH={rel}\n", encoding="utf-8")
    assert Path(find_exiftool(env_file=env_file)).resolve() == fake_exiftool.resolve()

    # Invalid path in .env fails clearly, while --exiftool override still wins
    env_file.write_text("EXIFTOOL_PATH=/no/such/exiftool_binary\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        find_exiftool(env_file=env_file)
    assert (
        Path(find_exiftool(override=str(fake_exiftool), env_file=env_file)).resolve()
        == fake_exiftool.resolve()
    )


def test_parse_exif_timestamp_ignores_tz_and_subseconds() -> None:
    expected = datetime(2026, 1, 2, 12, 34, 56)
    for raw in (
        "2026:01:02 12:34:56",
        "2026:01:02 12:34:56Z",
        "2026:01:02 12:34:56+08:00",
        "2026:01:02 12:34:56+0800",
        "2026:01:02 12:34:56-05:00",
        "2026:01:02 12:34:56.789",
        "2026:01:02 12:34:56.789+08:00",
        "2026-01-02T12:34:56.123Z",
    ):
        assert parse_exif_timestamp(raw) == (expected, True)

    assert parse_exif_timestamp("2026:01:02") == (datetime(2026, 1, 2), False)
    assert parse_exif_timestamp("0000:00:00 00:00:00") is None
    assert parse_exif_timestamp("2026:13:45 00:00:00") is None


def test_bundled_pattern_json_parses_all_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    patterns, source = load_patterns_with_source()
    assert source is not None and source.name == "pattern.json"

    m1 = parse_filename_timestamp("clip=_=2026-01-02T123456.789Z_1.mp4", patterns)
    assert m1.matched and m1.precision == "datetime"
    assert m1.timestamp == datetime(2026, 1, 2, 12, 34, 56)

    m2 = parse_filename_timestamp("clip__2026-01-02T123456Z (1).jpg", patterns)
    assert m2.matched and m2.precision == "datetime"
    assert m2.timestamp == datetime(2026, 1, 2, 12, 34, 56)

    m3 = parse_filename_timestamp("2026-01-02 12.34.56 (1).png", patterns)
    assert m3.matched and m3.precision == "datetime"
    assert m3.timestamp == datetime(2026, 1, 2, 12, 34, 56)

    for name in (
        "260102 photo.jpg",
        "260102-photo_1.jpg",
        "260102.jpg",
        "260102_photo (1).mp4",
    ):
        m = parse_filename_timestamp(name, patterns)
        assert m.matched and m.precision == "date"
        assert m.timestamp == datetime(2026, 1, 2)

    bad_date = parse_filename_timestamp("261399_photo.jpg", patterns)
    assert bad_date.matched and bad_date.timestamp is None

    non_compliant = parse_filename_timestamp("IMG_1234.jpg", patterns)
    assert not non_compliant.matched


def test_audit_directories_categorizes_all_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    patterns, source = load_patterns_with_source()
    assert patterns and source is not None

    scan_dir = tmp_path / "media"
    scan_dir.mkdir()
    nested = scan_dir / "nested"
    nested.mkdir()
    # Non-recursive: nested file should not be scanned.
    (nested / "nested_ignored.jpg").write_bytes(b"nested")

    f_ok_full = scan_dir / "post__2026-01-02T123456Z_1.jpg"
    f_ok_yymmdd = scan_dir / "260102 photo (1).mp4"
    f_non_compliant = scan_dir / "[bad] IMG_0001.jpg"
    f_invalid_date = scan_dir / "261399-invalid.jpg"
    f_missing = scan_dir / "260102_missing.png"
    f_mismatch = scan_dir / "post=_=2026-01-02T123456.789Z.jpg"
    f_partial = scan_dir / "2026-01-02 12.34.56_1.mov"
    f_error = scan_dir / "260102.broken.jpg"

    for path in (
        f_ok_full,
        f_ok_yymmdd,
        f_non_compliant,
        f_invalid_date,
        f_missing,
        f_mismatch,
        f_partial,
        f_error,
    ):
        path.write_bytes(b"fixture")

    fixture_map = {
        str(f_ok_full.resolve()): {
            "EXIF:DateTimeOriginal": "2026:01:02 12:34:56+08:00",
            "EXIF:CreateDate": "2026:01:02 12:34:56.789Z",
            "QuickTime:MediaCreateDate": "0000:00:00 00:00:00",
        },
        str(f_ok_yymmdd.resolve()): {
            "QuickTime:CreateDate": "2026:01:02 23:59:59+0800",
            "QuickTime:ModifyDate": "2026:01:02 01:02:03Z",
        },
        str(f_missing.resolve()): {
            "QuickTime:MediaCreateDate": "0000:00:00 00:00:00",
        },
        str(f_mismatch.resolve()): {
            "EXIF:DateTimeOriginal": "2026:01:03 12:34:56Z",
            "EXIF:ModifyDate": "2026:01:03 12:34:56+08:00",
        },
        str(f_partial.resolve()): {
            "QuickTime:CreateDate": "2026:01:02 12:34:56+08:00",
            "QuickTime:ModifyDate": "2026:01:05 09:00:00+08:00",
        },
        str(f_error.resolve()): {
            "ExifTool:Error": "File format error",
        },
    }
    fixture_file = tmp_path / "exif_map.json"
    fixture_file.write_text(json.dumps(fixture_map), encoding="utf-8")

    program = tmp_path / "batch_exiftool.py"
    program.write_text(
        f"""
import json
import sys
from pathlib import Path

mapping = json.loads(Path({str(fixture_file)!r}).read_text(encoding="utf-8"))
files = [arg for arg in sys.argv[1:] if not arg.startswith("-")]
out = []
for f in files:
    resolved = str(Path(f).resolve())
    entry = {{"SourceFile": f}}
    entry.update(mapping.get(resolved, {{}}))
    out.append(entry)
print(json.dumps(out))
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        launcher = tmp_path / "batch_exiftool.cmd"
        launcher.write_text(f'@"{sys.executable}" "{program}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "batch_exiftool"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{program}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o700)

    report = audit_directories(
        directories=[scan_dir],
        executable=str(launcher),
        patterns=patterns,
        pattern_source=str(source),
    )

    assert report.total_files == 8
    assert report.compliant_count == 2
    assert report.non_compliant_count == 6
    assert [i.path.name for i in report.by_reason("compliant")] == sorted(
        [f_ok_full.name, f_ok_yymmdd.name], key=str.lower
    )
    assert [i.path.name for i in report.by_reason("pattern_non_compliant")] == [
        f_non_compliant.name
    ]
    assert [i.path.name for i in report.by_reason("invalid_filename_timestamp")] == [
        f_invalid_date.name
    ]
    assert [i.path.name for i in report.by_reason("missing_timestamp")] == [
        f_missing.name
    ]
    assert [i.path.name for i in report.by_reason("timestamp_mismatch")] == [
        f_mismatch.name
    ]
    assert [i.path.name for i in report.by_reason("partial_timestamp_mismatch")] == [
        f_partial.name
    ]
    assert [i.path.name for i in report.by_reason("exiftool_error")] == [f_error.name]

    # Ensure Rich markup formatting safely escapes brackets in filenames.
    rendered = format_audit_entry(
        report.by_reason("pattern_non_compliant")[0], show_parent=False
    )
    assert "\\[bad]" in rendered
