# Media metadata v1

These commands retain the v1 arguments. For folder-date and prefix-date updates or read-only inspection, see the [v2 tools](../v2/README.md). Use Python 3.11 or newer and uv — run from inside `media_metadata/v1/` (`uv run python ...`) or from the repository root with `--package media-metadata`.

## Update media metadata

[`update_media_metadata.py`](update_media_metadata.py) scans the files immediately inside the input directories and writes timestamps in place. It recognizes filenames with a timestamp after `=_=` or `__`, filenames starting with `YYYY-MM-DD HH.MM.SS`, and filenames starting with `YYMMDD` followed by a space or hyphen. UTC timestamps use the form `YYYY-MM-DDTHHMMSSZ`, with optional fractional seconds.

The updater looks for ExifTool in the working directory under the name `exiftool` (`exiftool.exe` on Windows). It also writes `0Match.log`, `0NotMatch.log`, and `0FileChanged.log` there. Files it cannot process may be moved to `failed/` or `riff/` in that directory.

```sh
uv run --package media-metadata python media_metadata/v1/update_media_metadata.py --directory "./photos,./videos" --workers 50 --verbose
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--directory DIRS` | No | Comma-separated input directories. Defaults to `/data`. |
| `--workers PERCENT` | No | Percentage of available CPU threads. Defaults to `80`. Use `all` for all available threads. |
| `--verbose` | No | Show per-file details in place of the progress bar. |
| `-h`, `--help` | No | Show command help. |

## Copy mislabeled WEBP files

[`convert_jpg_to_webp.py`](convert_jpg_to_webp.py) detects files that already contain WEBP data. It copies them to `changed/` with a `.webp` extension and moves original JPG and JPEG files to `processed/`. Both output directories are relative to the working directory.

```sh
uv run --package media-metadata python media_metadata/v1/convert_jpg_to_webp.py "./photos,./videos"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `DIRS` | Yes | Comma-separated input directories, passed as one positional argument. |
| `--exiftool PATH` | No | Override the ExifTool location. See the [v2 ExifTool lookup rules](../v2/README.md#requirements). |
| `-h`, `--help` | No | Show command help. |
