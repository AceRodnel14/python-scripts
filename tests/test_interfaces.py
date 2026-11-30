import asyncio
import json
import sys
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest
from textual.widgets import DataTable

from list_files.list_files_by_date import FileListerApp
from list_files.list_files_side_by_side import DirCompare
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
