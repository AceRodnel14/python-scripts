import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from media_metadata.v2._exiftool import (
    find_exiftool,
    parse_exif_timestamp,
    write_timestamps_batch,
)
from media_metadata.v2._patterns import (
    load_patterns_with_source,
    parse_filename_timestamp,
)
from media_metadata.v2.check_media_compliance import (
    MAX_PROGRESS_LINES,
    FileAudit,
    audit_directories,
    build_fix_tasks,
    evaluate_file_metadata,
    fix_and_verify_items,
    format_audit_entry,
    format_progress_lines,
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

    for platform_name in (
        "__maayaa_my_--instagram--_2026-12-04T215259+0800_0.jpg",
        "__user_--x--_2026-12-04T215259+0800_1.mp4",
        "__user_--reddit--_2026-12-04T215259.123Z_0.png",
    ):
        mp = parse_filename_timestamp(platform_name, patterns)
        assert mp.matched and mp.precision == "datetime"
        assert mp.timestamp == datetime(2026, 12, 4, 21, 52, 59)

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

    # Timestamp-fixable items include missing, full mismatch, and partial mismatch only.
    fixable_names = [item.path.name for item in report.fixable_items]
    assert fixable_names == sorted(
        [f_missing.name, f_mismatch.name, f_partial.name], key=str.lower
    )
    tasks = build_fix_tasks(report.fixable_items)
    assert len(tasks) == 3
    partial_task = next(t for t in tasks if t[0].name == f_partial.name)
    assert partial_task[2] == ("QuickTime:ModifyDate",)


def test_format_progress_lines_caps_at_max_lines() -> None:
    lines = [f"step {i}" for i in range(25)]
    rendered = format_progress_lines("Progress header", lines)
    split = rendered.splitlines()
    assert len(split) == MAX_PROGRESS_LINES
    assert "Progress header" in split[0]
    assert "step 24" in split[-1]
    assert "step 0" not in rendered


def test_write_timestamps_batch_updates_tags_and_reports_failures(
    tmp_path: Path,
) -> None:
    good = tmp_path / "260102_ok.mp4"
    bad = tmp_path / "260102_fail.jpg"
    good.write_bytes(b"ok")
    bad.write_bytes(b"bad")

    recorded = tmp_path / "argfile_copy.txt"
    program = tmp_path / "argfile_exiftool.py"
    program.write_text(
        f"""
import sys
from pathlib import Path

args = sys.argv[1:]
argfile = Path(args[args.index("-@") + 1])
content = argfile.read_text(encoding="utf-8")
Path({str(recorded)!r}).write_text(content, encoding="utf-8")
blocks = content.split("\\n-execute\\n")
for idx, block in enumerate(blocks):
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    target = lines[-1]
    if target.endswith("_fail.jpg"):
        print("    0 image files updated")
        print(f"=md= {{idx}}")
        print("Error: Not a valid JPG", file=sys.stderr)
        print(f"=md= {{idx}}", file=sys.stderr)
    else:
        print("    1 image files updated")
        print(f"=md= {{idx}}")
        print(f"=md= {{idx}}", file=sys.stderr)
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        launcher = tmp_path / "argfile_exiftool.cmd"
        launcher.write_text(f'@"{sys.executable}" "{program}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "argfile_exiftool"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{program}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(0o700)

    progress_events: list[tuple[int, int, int, int, str]] = []
    outcomes = write_timestamps_batch(
        str(launcher),
        [
            (
                good,
                datetime(2026, 1, 2, 12, 34, 56),
                ("XMP-photoshop:DateCreated",),
                480,
            ),
            (bad, datetime(2026, 1, 2, 0, 0, 0), (), 480),
        ],
        batch_size=2,
        on_progress=lambda d, t, u, f, msg: progress_events.append((d, t, u, f, msg)),
    )

    assert outcomes[0] == (good, True, None)
    assert outcomes[1][0] == bad and outcomes[1][1] is False
    assert "Not a valid JPG" in (outcomes[1][2] or "")
    assert progress_events == [
        (2, 2, 1, 1, "260102_fail.jpg (batch error: Error: Not a valid JPG)")
    ]

    arg_text = recorded.read_text(encoding="utf-8")
    for expected_flag in (
        "QuickTimeUTC=1",
        "-OffsetTime*=+08:00",
        "-AllDates=2026:01:02 12:34:56+08:00",
        "-CreationTime=2026:01:02 12:34:56+08:00",
        "-TrackCreateDate=2026:01:02 12:34:56+08:00",
        "-MediaCreateDate=2026:01:02 12:34:56+08:00",
        "-QuickTime:CreationDate=2026:01:02 12:34:56+08:00",
        "-FileModifyDate=2026:01:02 12:34:56+08:00",
        "-XMP-photoshop:DateCreated=2026:01:02 12:34:56+08:00",
    ):
        assert expected_flag in arg_text


def test_mp4_quicktime_utc_tags_match_offset_and_z_filenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    patterns, _ = load_patterns_with_source()

    # Exact case: +0800 filename with QuickTime/Track atoms stored in UTC (09:02:17)
    # and UserData/XMP tags stored in local time with +08:00 (17:02:17+08:00).
    mp4_plus8 = tmp_path / "rohyoonseo_--instagram--_2025-07-12T170217+0800_6.mp4"
    fn_plus8 = parse_filename_timestamp(mp4_plus8.name, patterns)
    assert fn_plus8.utc_timestamp == datetime(2025, 7, 12, 9, 2, 17)
    assert fn_plus8.tz_offset_minutes == 480

    valid_tags = {
        "QuickTime:CreateDate": "2025:07:12 09:02:17",
        "QuickTime:ModifyDate": "2025:07:12 09:02:17",
        "Track1:MediaCreateDate": "2025:07:12 09:02:17",
        "Track1:MediaModifyDate": "2025:07:12 09:02:17",
        "Track1:TrackCreateDate": "2025:07:12 09:02:17",
        "Track1:TrackModifyDate": "2025:07:12 09:02:17",
        "UserData:DateTimeOriginal": "2025:07:12 17:02:17+08:00",
        "XMP-exif:DateTimeOriginal": "2025:07:12 17:02:17+08:00",
        "XMP-xmp:CreateDate": "2025:07:12 17:02:17+08:00",
        "XMP-xmp:ModifyDate": "2025:07:12 17:02:17+08:00",
    }
    audit_ok = evaluate_file_metadata(mp4_plus8, fn_plus8, valid_tags, None)
    assert audit_ok.reason == "compliant"

    # A genuinely wrong QuickTime UTC timestamp still flags as partial mismatch.
    wrong_tags = dict(valid_tags)
    wrong_tags["QuickTime:CreateDate"] = "2025:07:12 10:00:00"
    audit_bad = evaluate_file_metadata(mp4_plus8, fn_plus8, wrong_tags, None)
    assert audit_bad.reason == "partial_timestamp_mismatch"

    # Z (UTC) filename where UserData/XMP was written in +08:00 local time.
    mp4_utc = tmp_path / "clip__2025-07-12T090217Z.mp4"
    fn_utc = parse_filename_timestamp(mp4_utc.name, patterns)
    assert (
        evaluate_file_metadata(mp4_utc, fn_utc, valid_tags, None).reason == "compliant"
    )

    # YYMMDD video written at midnight +08:00 -> QuickTime UTC falls on prior UTC day.
    mp4_yymmdd = tmp_path / "250712 clip.mp4"
    fn_yymmdd = parse_filename_timestamp(mp4_yymmdd.name, patterns)
    midnight_tags = {
        "QuickTime:CreateDate": "2025:07:11 16:00:00",
        "Track1:MediaCreateDate": "2025:07:11 16:00:00",
        "UserData:DateTimeOriginal": "2025:07:12 00:00:00+08:00",
    }
    assert (
        evaluate_file_metadata(mp4_yymmdd, fn_yymmdd, midnight_tags, None).reason
        == "compliant"
    )

    # Z-only filename keeps wall-clock time (21:52:59) in PC local TZ when writing
    # (tz_offset_minutes is None), and passes compliance when stamped in +08:00.
    mp4_z_old = tmp_path / "__maayaa_my_--instagram--_2026-12-04T215259Z.mp4"
    fn_z_old = parse_filename_timestamp(mp4_z_old.name, patterns)
    assert fn_z_old.timestamp == datetime(2026, 12, 4, 21, 52, 59)
    assert fn_z_old.tz_offset_minutes is None
    z_written_as_plus8 = {
        "QuickTime:CreateDate": "2026:12:04 13:52:59",
        "Track1:MediaCreateDate": "2026:12:04 13:52:59",
        "UserData:DateTimeOriginal": "2026:12:04 21:52:59+08:00",
        "XMP-xmp:CreateDate": "2026:12:04 21:52:59+08:00",
    }
    assert (
        evaluate_file_metadata(mp4_z_old, fn_z_old, z_written_as_plus8, None).reason
        == "compliant"
    )


def test_fix_and_verify_items_backup_cleanup_and_error_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    patterns, _ = load_patterns_with_source()

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    f_ok = dir_a / "260102_will_pass.jpg"
    f_still_bad = dir_a / "260102_still_bad.jpg"
    f_write_err = dir_b / "260102_write_err.jpg"
    f_ok.write_bytes(b"original-ok")
    f_still_bad.write_bytes(b"original-still-bad")
    f_write_err.write_bytes(b"original-write-err")

    # Pre-create an existing file in dir_a/processed/error/ to verify collision safety.
    existing_err_dir = dir_a / "processed" / "error"
    existing_err_dir.mkdir(parents=True)
    (existing_err_dir / f_still_bad.name).write_bytes(b"older-error-backup")

    from media_metadata.v2 import check_media_compliance

    def fake_write_batch(executable, tasks, batch_size=25, on_progress=None):
        results = []
        for task in tasks:
            path = task[0]
            if path == f_write_err:
                results.append((path, False, "Error: Not a valid JPG"))
            else:
                path.write_bytes(b"mutated-by-exiftool")
                results.append((path, True, None))
        return results

    def fake_read_all(executable, paths, batch_size=50, on_progress=None):
        out = {}
        for path in paths:
            if path == f_ok:
                out[path.resolve()] = (
                    {"EXIF:DateTimeOriginal": "2026:01:02 00:00:00+08:00"},
                    None,
                )
            elif path == f_still_bad:
                out[path.resolve()] = (
                    {"EXIF:DateTimeOriginal": "2026:01:09 00:00:00+08:00"},
                    None,
                )
        return out

    monkeypatch.setattr(
        check_media_compliance, "write_timestamps_batch", fake_write_batch
    )
    monkeypatch.setattr(check_media_compliance, "read_all_timestamps", fake_read_all)

    items = [
        FileAudit(
            path=path,
            reason="timestamp_mismatch",
            filename_match=parse_filename_timestamp(path.name, patterns),
        )
        for path in (f_ok, f_still_bad, f_write_err)
    ]

    progress_log: list[tuple[int, int, int, int, str]] = []
    outcomes = fix_and_verify_items(
        "/usr/bin/exiftool",
        items,
        batch_size=10,
        on_progress=lambda d, t, v, f, msg: progress_log.append((d, t, v, f, msg)),
    )

    assert len(outcomes) == 3
    # 1. f_ok: source updated & kept, backup copy deleted, processed/ folder kept.
    assert outcomes[0].ok is True
    assert f_ok.read_bytes() == b"mutated-by-exiftool"
    assert (dir_a / "processed").is_dir()
    assert not (dir_a / "processed" / f_ok.name).exists()

    # 2. f_still_bad: source deleted, original backup moved to processed/error/ without overwriting existing file.
    assert outcomes[1].ok is False
    assert not f_still_bad.exists()
    assert not (dir_a / "processed" / f_still_bad.name).exists()
    assert (existing_err_dir / f_still_bad.name).read_bytes() == b"older-error-backup"
    assert outcomes[1].error_backup == existing_err_dir / "260102_still_bad (1).jpg"
    assert outcomes[1].error_backup.read_bytes() == b"original-still-bad"

    # 3. f_write_err: source deleted, original backup moved into dir_b/processed/error/.
    assert outcomes[2].ok is False
    assert not f_write_err.exists()
    assert (dir_b / "processed").is_dir()
    assert not (dir_b / "processed" / f_write_err.name).exists()
    assert outcomes[2].error_backup == dir_b / "processed" / "error" / f_write_err.name
    assert outcomes[2].error_backup.read_bytes() == b"original-write-err"

    assert progress_log[-1][:4] == (3, 3, 1, 2)
