import argparse
import csv
import json
import logging
import tempfile
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytz
import requests
from requests.auth import HTTPBasicAuth

WORK_HOURS_PER_DAY = 7
REQUEST_TIMEOUT = 30
logger = logging.getLogger(__name__)
Record = dict[str, Any]


def calculate_required_work_hours(
    start_date: date, end_date: date, holiday_count: int = 0
) -> tuple[int, int]:
    workdays = sum(
        (start_date + timedelta(days=offset)).weekday() < 5
        for offset in range((end_date - start_date).days + 1)
    )
    return (workdays - holiday_count) * WORK_HOURS_PER_DAY, workdays


def iter_issues(session: requests.Session, url: str, jql: str) -> Iterator[Record]:
    params: Record = {"jql": jql, "fields": "key,summary", "maxResults": 100}
    seen_tokens = set()
    while True:
        response = session.get(
            f"{url}/rest/api/3/search/jql", params=params, timeout=REQUEST_TIMEOUT
        )
        response.raise_for_status()
        page = response.json()
        yield from page["issues"]
        token = page.get("nextPageToken")
        if page.get("isLast") is True or (not token and "isLast" not in page):
            return
        if not token or token in seen_tokens:
            raise ValueError("Jira issue search did not advance to the next page")
        seen_tokens.add(token)
        params["nextPageToken"] = token


def iter_worklogs(
    session: requests.Session, url: str, issue_key: str
) -> Iterator[Record]:
    offset = 0
    while True:
        response = session.get(
            f"{url}/rest/api/3/issue/{issue_key}/worklog",
            params={"startAt": offset, "maxResults": 100},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        page = response.json()
        worklogs = page["worklogs"]
        if page["startAt"] != offset:
            raise ValueError(
                f"Jira returned an unexpected worklog offset for {issue_key}"
            )
        yield from worklogs
        offset += len(worklogs)
        if offset >= page["total"]:
            return
        if not worklogs:
            raise ValueError(f"Jira worklog pagination did not advance for {issue_key}")


def flatten_comment(comment: str | Record | None) -> str:
    if isinstance(comment, str):
        return comment
    if not isinstance(comment, dict):
        return ""
    return comment.get("text", "") + "".join(
        flatten_comment(part) for part in comment.get("content", [])
    )


def export_worklogs(config_path: Path) -> Path:
    config_path = config_path.resolve(strict=True)
    with config_path.open(encoding="utf-8") as handle:
        config = json.load(handle)

    domain = config["jira_domain"].rstrip("/")
    email = config["email"]
    timezone = pytz.timezone(config.get("timezone_str", "UTC"))
    start = date.fromisoformat(config["start_month"])
    end = date.fromisoformat(config["end_month"])
    if end < start:
        raise ValueError("end_month must be on or after start_month")
    required_hours, total_weekdays = calculate_required_work_hours(
        start, end, config.get("number_of_holidays", 0)
    )

    jql = f'worklogAuthor = "{email}" AND worklogDate >= "{start}" AND worklogDate <= "{end}"'
    csv_path = config_path.with_name(f"generated_{start}_{end}.csv")
    grand_total_seconds = 0
    with tempfile.TemporaryDirectory(dir=config_path.parent) as directory:
        staged_csv = Path(directory) / "report.csv"
        staged_config = Path(directory) / "config.json"
        with (
            requests.Session() as session,
            staged_csv.open("w", newline="", encoding="utf-8") as handle,
        ):
            session.auth = HTTPBasicAuth(email, config["api_token"])
            session.headers["Accept"] = "application/json"
            writer = csv.writer(handle)
            writer.writerow(["Ticket", "Date", "Hours", "Comment"])
            for issue in iter_issues(session, domain, jql):
                issue_key = issue["key"]
                issue_seconds = 0
                for worklog in iter_worklogs(session, domain, issue_key):
                    if worklog.get("author", {}).get("emailAddress") != email:
                        continue
                    entered = datetime.fromisoformat(worklog["started"])
                    if entered.tzinfo is None:
                        raise ValueError(f"Worklog for {issue_key} has no time zone")
                    local_date = entered.astimezone(timezone).date()
                    if start <= local_date <= end:
                        seconds = worklog["timeSpentSeconds"]
                        issue_seconds += seconds
                        writer.writerow(
                            [
                                issue_key,
                                local_date,
                                round(seconds / 3600, 2),
                                flatten_comment(worklog.get("comment")).strip(),
                            ]
                        )
                grand_total_seconds += issue_seconds
                if issue_seconds:
                    print(
                        f"{issue_key} - {issue['fields']['summary']}: {issue_seconds / 3600:.2f}h"
                    )

        config["csv_file"] = csv_path.name
        with staged_config.open("w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)
            handle.write("\n")
        staged_config.chmod(config_path.stat().st_mode & 0o777)
        staged_csv.replace(csv_path)
        staged_config.replace(config_path)

    actual_hours = grand_total_seconds / 3600
    percentage = actual_hours / required_hours * 100 if required_hours > 0 else 0
    print(f"Required hours ({total_weekdays} weekdays): {required_hours:.2f}h")
    print(
        f"Logged hours: {actual_hours:.2f}h ({actual_hours / WORK_HOURS_PER_DAY:.2f} work days)"
    )
    print(
        f"Difference from required: {required_hours - actual_hours:.2f}h ({percentage:.1f}% logged)"
    )
    return csv_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Export Jira worklogs as CSV.")
    parser.add_argument(
        "--config", type=Path, help="Path to the Jira configuration JSON."
    )
    args = parser.parse_args()
    config_path = args.config
    if config_path is None:
        local_config = Path("config.json")
        config_path = (
            local_config
            if local_config.exists()
            else Path(__file__).with_name("config.json")
        )

    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    try:
        csv_path = export_worklogs(config_path)
    except requests.RequestException as exc:
        if exc.response is not None:
            logger.error("Jira request failed (HTTP %s)", exc.response.status_code)
        else:
            logger.error("Jira request failed (%s)", type(exc).__name__)
        return 1
    except (OSError, KeyError, ValueError, TypeError) as exc:
        logger.error("%s", exc)
        return 1

    print(f"CSV written to {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
