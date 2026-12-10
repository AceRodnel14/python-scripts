import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest
from textual.widgets import Collapsible, DataTable

from list_files.list_files_by_date import FileListerApp
from list_files.list_files_side_by_side import DirCompare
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
            section = pilot.app.query_one("#section_pattern_non_compliant", Collapsible)
            assert section.collapsed is True
            await pilot.press("e")
            assert section.collapsed is False
            await pilot.press("c")
            assert section.collapsed is True

    asyncio.run(mount())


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
