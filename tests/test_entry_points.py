import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CLI_FOLDERS = (
    "file_organizer",
    "immich_tools",
    "jellyfin_tools",
    "jira_worklog_export",
    "list_files",
    "media_metadata",
    "uptime_kuma_export",
)
SCRIPTS = sorted(
    path.relative_to(ROOT).as_posix()
    for folder in CLI_FOLDERS
    for path in (ROOT / folder).rglob("*.py")
    if not path.name.startswith("_")
)


@pytest.mark.parametrize("script", SCRIPTS)
def test_cli_help(script: str, tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout.lower()
    assert not list(tmp_path.iterdir())
