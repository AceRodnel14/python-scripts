import csv
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from jira_worklog_export import export


def response(data: dict[str, object], status: int = 200) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result.encoding = "utf-8"
    result.raw = MagicMock()
    result._content = json.dumps(data).encode()
    return result


def issue(key: str) -> dict[str, object]:
    return {"key": key, "fields": {"summary": "Example issue"}}


def worklog(hours: int) -> dict[str, object]:
    return {
        "author": {"emailAddress": "user@example.invalid"},
        "started": "2026-01-01T10:00:00.000+0000",
        "timeSpentSeconds": hours * 3600,
        "comment": {"content": [{"content": [{"text": "Example comment"}]}]},
    }


@pytest.mark.parametrize("fail", [False, True])
def test_export_paginates_and_preserves_previous_report_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    config_path = tmp_path / "config.json"
    config = {
        "jira_domain": "https://jira.example.invalid",
        "email": "user@example.invalid",
        "api_token": "fixture-token",
        "start_month": "2026-01-01",
        "end_month": "2026-01-02",
        "csv_file": "previous.csv",
    }
    config_path.write_text(json.dumps(config))
    report = tmp_path / "generated_2026-01-01_2026-01-02.csv"
    report.write_text("previous report")
    calls = []

    def get(url: str, *, params: dict[str, object], timeout: int) -> requests.Response:
        assert timeout == export.REQUEST_TIMEOUT
        calls.append((url, params.copy()))
        if url.endswith("/search/jql"):
            if "nextPageToken" not in params:
                return response(
                    {
                        "issues": [issue("TEST-1")],
                        "isLast": False,
                        "nextPageToken": "page-2",
                    }
                )
            return response({"issues": [issue("TEST-2")], "isLast": True})
        if url.endswith("/TEST-1/worklog"):
            offset = params["startAt"]
            assert offset in {0, 1}
            if fail and offset == 1:
                return response({}, status=500)
            return response({"worklogs": [worklog(1)], "startAt": offset, "total": 2})
        assert url.endswith("/TEST-2/worklog")
        return response({"worklogs": [worklog(2)], "startAt": 0, "total": 1})

    session = MagicMock()
    session.__enter__.return_value = session
    session.get.side_effect = get
    monkeypatch.setattr(export.requests, "Session", lambda: session)

    if fail:
        with pytest.raises(requests.HTTPError):
            export.export_worklogs(config_path)
        assert report.read_text() == "previous report"
        assert json.loads(config_path.read_text()) == config
        assert len(list(tmp_path.iterdir())) == 2
    else:
        assert export.export_worklogs(config_path) == report
        assert len(calls) == 5
        assert calls[3][1]["nextPageToken"] == "page-2"
        with report.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert [row["Ticket"] for row in rows] == ["TEST-1", "TEST-1", "TEST-2"]
        assert [row["Hours"] for row in rows] == ["1.0", "1.0", "2.0"]
        assert all(row["Comment"] == "Example comment" for row in rows)
        assert json.loads(config_path.read_text())["csv_file"] == report.name
