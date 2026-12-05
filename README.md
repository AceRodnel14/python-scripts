# PyScripts

MOST OF THE SCRIPTS WERE CREATED WITH THE HELP OF AI. THE COMMANDS/ FUNCTIONS USED ARE SUGGESTED BY AI. I WORKED ON THE LOGIC AND FLOW OF THINGS.

This repository is the archive of various (sometimes random) Python scripts that I have. Some are still used. Some are maintained/ updated when bugs are caught.

## Running the scripts

Use Python 3.11 or newer and run these commands from the repository root. uv installs the locked dependencies for the selected tool.

| Tool | Example |
| --- | --- |
| [File organizer](file_organizer/README.md) | `uv run --no-dev python file_organizer/categorize_files.py --help` |
| [Instagram auto-downloaders](chrome_extension_media_downloader/README.md) | `uv run chrome_extension_media_downloader/ig_auto.py` |
| [X photo downloader](chrome_extension_media_downloader/README.md#download-x-photos-with-twitter_autopy) | `uv run chrome_extension_media_downloader/twitter_auto.py` |
| [Immich album folders](immich_tools/README.md) | `uv run --no-dev python immich_tools/create_subdirs_for_albums.py --help` |
| [Jira worklog export](jira_worklog_export/README.md) | `uv run --no-dev --group jira python jira_worklog_export/export.py --help` |
| [File listings](list_files/README.md) | `uv run --no-dev --group textual python list_files/list_files_by_date.py --help` |
| [Media metadata](media_metadata/README.md) | `uv run --no-dev python media_metadata/v2/update_by_folder.py --help` |
| [Uptime Kuma monitor export](uptime_kuma_export/README.md) | `uv run --no-dev --group kuma python uptime_kuma_export/export_monitors.py --help` |

The v1 media commands are documented under [media_metadata/v1](media_metadata/v1/README.md).

## Local checks

```sh
uv lock --check
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```

---

_Developed with assistance from AI (GPT-6 in Codex, Gemini 4 Neon in Antigravity)._
