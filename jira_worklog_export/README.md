# Jira worklog export

Use Python 3.11 or newer and uv. Dependencies are declared in [`pyproject.toml`](pyproject.toml). Run from inside `jira_worklog_export/` (`uv run python export.py`, `uv run streamlit run view.py`) or from the repository root with `--package jira-worklog-export`.

## Configuration

Copy [`config.example.json`](config.example.json) to `config.json` in this directory. Both scripts look for `config.json` in the working directory first, then beside the scripts. To select a different file, use `--config`. Keep the populated file local.

| Key | Required | Value |
| --- | --- | --- |
| `jira_domain` | Yes | Base Jira Cloud URL. |
| `email` | Yes | Email used to authenticate and select worklogs. |
| `api_token` | Yes | Jira API token. |
| `start_month` | Yes | First day to include, in `YYYY-MM-DD` format. |
| `end_month` | Yes | Last day to include, in `YYYY-MM-DD` format. |
| `timezone_str` | No | Timezone for worklog dates. Defaults to `UTC`. |
| `number_of_holidays` | No | Number of holidays to deduct from the expected weekday count. Defaults to `0`. |
| `csv_file` | No | Report path relative to the configuration file, or an absolute path. A successful export sets this field. |

## Export worklogs

[`export.py`](export.py) retrieves worklogs across the configured date range and writes `generated_<start>_<end>.csv` beside the config. It replaces the report after all Jira pages have been retrieved successfully.

```sh
uv run --package jira-worklog-export python jira_worklog_export/export.py
uv run --package jira-worklog-export python jira_worklog_export/export.py --config "./jira_worklog_export/config.json"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--config FILE` | No | Path to the Jira JSON configuration. |
| `-h`, `--help` | No | Show exporter help. |

## View the report

[`view.py`](view.py) opens the CSV named in the config and renders a weekly hours chart and table. Use **Previous Week** and **Next Week** to change weeks.

```sh
uv run --package jira-worklog-export streamlit run jira_worklog_export/view.py
uv run --package jira-worklog-export streamlit run jira_worklog_export/view.py -- --config "./jira_worklog_export/config.json"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--config FILE` | No | Path to the viewer’s JSON configuration. Pass this after Streamlit’s `--` separator. |
| `-h`, `--help` | No | Show the app’s arguments with `uv run --package jira-worklog-export python jira_worklog_export/view.py --help`. |
