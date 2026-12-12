# Media metadata v2

These tools inspect media timestamps, preview filename matches, and update timestamps by filename or directory date. Commands operate on the files immediately inside each input directory unless the script’s section describes a different layout.

## Requirements

Run with Python 3.11 or newer and uv — either from inside `media_metadata/v2/` (`uv run python <script>.py ...`) or from the repository root with `--package media-metadata`. Dependencies for this folder are declared in [`../pyproject.toml`](../pyproject.toml) (only `textual`, without unrelated repo tools). The commands that inspect file contents or write timestamps require ExifTool. Resolution order is `--exiftool PATH`, `EXIFTOOL_PATH` (or `EXIFTOOL`) in the environment, `EXIFTOOL_PATH` in `media_metadata/v2/.env` (copy [`.env.sample`](.env.sample) to `.env`), `PATH`, the v2 script directory, and the working directory.

The filename matcher uses `pattern.json` from the working directory when present and otherwise uses the [bundled patterns](pattern.json). Common filename forms include the following.

- `name=_=2026-01-02T123456.789Z.jpg`
- `name__2026-01-02T123456Z.jpg`
- `2026-01-02 12.34.56 photo.jpg`
- `260102 photo.jpg` or `260102-photo.jpg`

## Update media metadata

[`update_media_metadata.py`](update_media_metadata.py) writes timestamps extracted from matching filenames to the media files. It writes `0Match.log`, `0NotMatch.log`, and `0FileChanged.log` in the working directory. Files it cannot process may be moved to `failed/` or `riff/` there.

```sh
uv run --package media-metadata python media_metadata/v2/update_media_metadata.py --dir "./photos,./videos" --workers 50 --verbose
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIRS` | No | Comma-separated input directories. Defaults to `/data`. |
| `--workers PERCENT` | No | Percentage of available CPU threads. Defaults to `80`. Use `all` for all available threads. |
| `--verbose` | No | Show per-file details in place of the progress bar. |
| `--exiftool PATH` | No | Override the ExifTool location. |
| `-h`, `--help` | No | Show command help. |

## Check pattern and timestamp compliance

[`check_media_compliance.py`](check_media_compliance.py) opens a Textual TUI that displays compact live scan progress (up to 10 lines), then shows a summary of compliant and non-compliant files grouped into clickable dropdowns by reason (pattern non-compliant, invalid filename date/timestamp, missing embedded timestamp, full or partial timestamp mismatch across embedded ExifTool attributes, and ExifTool read errors). `YYMMDD` filenames match on date only; complete timestamps compare up to the second while ignoring fractional seconds, timezones (`Z`, `+0800`, `+08:00`, etc.), and trailing suffixes like `_1` or `(1)`. When timestamp-only issues are found (missing, full mismatch, or partial mismatch on files with valid filename timestamps), an **Update timestamp issue(s) with ExifTool** button lets you safely batch-update those files with live progress: each file is copied into a `processed/` folder inside its target directory, the source is updated and re-checked with ExifTool, the backup copy is deleted when compliant (leaving `processed/` in place), or — if the file still fails compliance or errors — the untouched backup is moved to `processed/error/` and the non-compliant source is removed.

```sh
uv run --package media-metadata python media_metadata/v2/check_media_compliance.py --dir "./photos,./videos"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIRS` | Yes | Comma-separated directories to scan (non-recursive). |
| `--exiftool PATH` | No | Override the ExifTool location (takes precedence over `EXIFTOOL_PATH` in `media_metadata/v2/.env`). |
| `-h`, `--help` | No | Show command help. |

## Browse filename matches

[`check_media_metadata.py`](check_media_metadata.py) opens a read-only Textual view of filename matches. Use **Show matched files** or **Show not matched files** to inspect the results.

```sh
uv run --package media-metadata python media_metadata/v2/check_media_metadata.py --dir "./photos,./videos"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIRS` | Yes | Comma-separated directories containing the filenames to check. |
| `-h`, `--help` | No | Show command help. |

## Test filename patterns

[`check_media_metadata_ui.py`](check_media_metadata_ui.py) opens a Textual form. Enter one filename per line and select **Check Patterns** to see which pattern each name matches. The form reads the text you enter without opening those media files.

```sh
uv run --package media-metadata python media_metadata/v2/check_media_metadata_ui.py
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `-h`, `--help` | No | Show command help. |

## Read file timestamps

[`check_file_timestamps.py`](check_file_timestamps.py) prints `DateTimeOriginal`, `CreateDate`, `CreationTime`, and `ModifyDate` without modifying files.

```sh
uv run --package media-metadata python media_metadata/v2/check_file_timestamps.py --dir "./photos"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIRS` | Yes | Comma-separated directories containing the files to inspect. |
| `--exiftool PATH` | No | Override the ExifTool location. |
| `-h`, `--help` | No | Show command help. |

## Copy mislabeled WEBP files

[`convert_jpg_to_webp.py`](convert_jpg_to_webp.py) checks the actual file type. It copies files that contain WEBP data under another extension to `changed/` with a `.webp` extension. It moves original JPG and JPEG files to `processed/`. Both output directories are relative to the working directory.

```sh
uv run --package media-metadata python media_metadata/v2/convert_jpg_to_webp.py --dir "./photos,./videos"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIRS` | Yes | Comma-separated directories containing the files to scan. |
| `--exiftool PATH` | No | Override the ExifTool location. |
| `-h`, `--help` | No | Show command help. |

## Update timestamps by folder

[`update_by_folder.py`](update_by_folder.py) looks for immediate child directories named `YYMMDD` and sets the timestamps of supported media inside them to midnight on that date. For example, pass `--dir "./albums"` to process files in `./albums/260102/`.

```sh
uv run --package media-metadata python media_metadata/v2/update_by_folder.py --dir "./albums" --workers 50 --dry-run
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIRS` | Yes | Comma-separated parent directories containing the `YYMMDD` folders. |
| `--workers PERCENT` | No | An integer from `1` through `100`, or `all` for all available threads. Defaults to `80`. |
| `--dry-run` | No | Preview target timestamps without invoking ExifTool or changing files. |
| `--exiftool PATH` | No | Override the ExifTool location for writes. |
| `-h`, `--help` | No | Show command help. |

## Update timestamps by filename prefix

[`update_by_prefix.py`](update_by_prefix.py) sets timestamps to midnight using the `YYMMDD` at the start of each filename. It skips files whose `DateTimeOriginal` already matches.

```sh
uv run --package media-metadata python media_metadata/v2/update_by_prefix.py --dir "./photos" --dry-run
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIRS` | Yes | Comma-separated directories containing the media files. |
| `--dry-run` | No | Read current timestamps and preview updates without changing files. Requires ExifTool. |
| `--exiftool PATH` | No | Override the ExifTool location. |
| `-h`, `--help` | No | Show command help. |

The folder and prefix updaters interpret `YY` as `20YY` and handle JPG, JPEG, PNG, HEIC, MP4, MOV, AVI, and MKV files. They exit nonzero when a requested ExifTool operation fails.
