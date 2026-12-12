import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest
from textual.widgets import Button, Collapsible, DataTable, Static

from list_files.list_files_by_date import FileListerApp
from list_files.list_files_side_by_side import DirCompare
from media_metadata.v2 import check_media_compliance
from media_metadata.v2._patterns import FilenameMatch
from media_metadata.v2.check_media_compliance import (
    AuditReport,
    ComplianceApp,
    FileAudit,
    TagCheck,
)
from media_metadata.v2.check_media_metadata_ui import PatternTester

ROOT = Path(__file__).resolve().parents[1]


def test_textual_file_views_mount(tmp_path: Path) -> None:
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    file = first / "sample.txt"
    file.touch()

    async def mount() -> None:
        app = FileListerApp([(str(file), "2026-01-01 00:00:00")], "creation")
        async with app.run_test():
            assert app.query_one(DataTable).row_count == 1

        app = DirCompare([first, second])
        async with app.run_test():
            assert app.query_one(DataTable).row_count == 2

        async with PatternTester().run_test() as pilot:
            assert await pilot.click("#check_btn")

        report = AuditReport(
            directories=[first],
            executable="/usr/bin/exiftool",
            pattern_source="pattern.json",
            items=[
                FileAudit(
                    path=first / "IMG_1234.jpg",
                    reason="pattern_non_compliant",
                    filename_match=FilenameMatch(matched=False),
                ),
                FileAudit(
                    path=first / "260102 photo.jpg",
                    reason="timestamp_mismatch",
                    filename_match=FilenameMatch(
                        matched=True,
                        pattern=r"^(\d{6})\s+.*",
                        raw_value="260102",
                        timestamp=datetime(2026, 1, 2),
                        precision="date",
                    ),
                    tag_checks=(
                        TagCheck(
                            tag="EXIF:DateTimeOriginal",
                            raw_value="2026:01:05 10:00:00+08:00",
                            normalized="2026-01-05 10:00:00",
                            matches=False,
                        ),
                    ),
                ),
            ],
        )
        async with ComplianceApp(report).run_test() as pilot:
            await pilot.pause()
            section = pilot.app.query_one("#section_pattern_non_compliant", Collapsible)
            assert section.collapsed is True
            await pilot.press("e")
            assert section.collapsed is False
            await pilot.press("c")
            assert section.collapsed is True

            # Fix button is visible because there is 1 timestamp-mismatch file
            btn = pilot.app.query_one("#fix_timestamps_btn", Button)
            assert not btn.disabled
            assert "1 timestamp-only issue(s)" in str(btn.label)

    asyncio.run(mount())


def test_compliance_app_fix_button_updates_without_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "260102 photo.jpg"
    target.write_bytes(b"fixture")

    called: list[int] = []

    def fake_write_batch(executable, items, batch_size=25, on_progress=None):
        called.append(len(items))
        return [(target, True, None)]

    def fake_read_all(executable, paths, batch_size=50, on_progress=None):
        return {
            target.resolve(): (
                {"EXIF:DateTimeOriginal": "2026:01:02 00:00:00+08:00"},
                None,
            )
        }

    monkeypatch.setattr(
        check_media_compliance, "write_timestamps_batch", fake_write_batch
    )
    monkeypatch.setattr(check_media_compliance, "read_all_timestamps", fake_read_all)

    report = AuditReport(
        directories=[tmp_path],
        executable="/usr/bin/exiftool",
        pattern_source="pattern.json",
        items=[
            FileAudit(
                path=target,
                reason="partial_timestamp_mismatch",
                filename_match=FilenameMatch(
                    matched=True,
                    pattern=r"^(\d{6})\s+.*",
                    raw_value="260102",
                    timestamp=datetime(2026, 1, 2),
                    precision="date",
                ),
                tag_checks=(
                    TagCheck(
                        tag="EXIF:DateTimeOriginal",
                        raw_value="2026:01:02 10:00:00",
                        normalized="2026-01-02 10:00:00",
                        matches=True,
                    ),
                    TagCheck(
                        tag="EXIF:ModifyDate",
                        raw_value="2026:01:05 10:00:00",
                        normalized="2026-01-05 10:00:00",
                        matches=False,
                    ),
                ),
            ),
        ],
    )

    async def scenario() -> None:
        async with ComplianceApp(report).run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            btn = pilot.app.query_one("#fix_timestamps_btn", Button)
            assert "Update 1 timestamp issue(s) with ExifTool" in str(btn.label)
            await pilot.click("#fix_timestamps_btn")
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            assert called == [1]
            assert btn.disabled is True
            assert "Verified 1/1 (error: 0)" in str(btn.label)
            progress = str(pilot.app.query_one("#progress_box", Static).render())
            assert (
                "ExifTool update finished: 1/1 compliant (backups deleted)" in progress
            )
            assert (tmp_path / "processed").is_dir()
            assert not (tmp_path / "processed" / target.name).exists()
            assert target.exists()

    asyncio.run(scenario())


def test_compliance_app_live_scan_populates_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "260102 photo.jpg"
    target.write_bytes(b"fixture")

    def fake_read_all(executable, paths, batch_size=50, on_progress=None):
        if on_progress is not None:
            on_progress(1, 1, target.name)
        return {
            target.resolve(): ({"EXIF:DateTimeOriginal": "2026:01:02 10:00:00"}, None)
        }

    monkeypatch.setattr(check_media_compliance, "read_all_timestamps", fake_read_all)

    async def scenario() -> None:
        app = ComplianceApp(
            directories=[tmp_path],
            executable="/usr/bin/exiftool",
            patterns=check_media_compliance.BUILTIN_PATTERNS,
            pattern_source="pattern.json",
        )
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            assert pilot.app.report is not None
            assert pilot.app.report.compliant_count == 1
            assert pilot.app.query_one("#progress_box", Static).has_class("hidden")
            assert pilot.app.query_one("#actions_bar").has_class("hidden")
            assert pilot.app.query_one("#section_compliant", Collapsible)

    asyncio.run(scenario())


def test_streamlit_view_renders_fixture_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = ROOT / "jira_worklog_export" / "view.py"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", [str(script)])
    (tmp_path / "config.json").write_text(json.dumps({"csv_file": "report.csv"}))
    (tmp_path / "report.csv").write_text(
        "Ticket,Date,Hours,Comment\nTEST-1,2026-01-01,1,test\n"
    )
    app = AppTest.from_file(str(script)).run(timeout=15)
    assert not app.exception
    assert len(app.table) == 1
