# Jellyfin Tools

Helper scripts for managing Jellyfin media libraries.

## `move_subtitles.py`

Scans `.srt` files in `--sub-dir`, strips the `.srt` extension plus trailing language/subtitle tags (such as `.en`, `.eng`, `.en-US`, `.zh-Hans`, `.forced`, `.default`, `.sdh`, `.cc`, `.hi`), recursively searches `--media-dir` for a matching video file (exact stem match first, then case-insensitive substring match), and moves each `.srt` beside its matched video without overwriting existing files.

Ambiguous matches (multiple matching videos), unmatched `.srt` files, and destination conflicts are skipped and reported clearly.

### Usage

Preview planned moves with `--dry-run`:

```sh
uv run --package jellyfin-tools python jellyfin_tools/move_subtitles.py \
  --sub-dir "./subtitles" \
  --media-dir "./media" \
  --dry-run
```

Run for real:

```sh
uv run --package jellyfin-tools python jellyfin_tools/move_subtitles.py \
  --sub-dir "./subtitles" \
  --media-dir "./media"
```

### Example `--dry-run` output

```text
[DRY RUN] Would move (1):
- zootopiablablabla.en.srt
    -> /path/to/media/Zootopia (2016)
    matched: zootopiablablabla 1080p BluRay.mkv (search: "zootopiablablabla")
Summary: 1 to move (dry run - no files moved).
```

## `create_folders.py`

Scans immediate subdirectories across `MEDIA_DIR` and optional `MEDIA_ALT_DIR`, builds the deduplicated list of library folders (formatting `first_rest` as `FIRST rest`), creates missing Jellyfin virtual folders, and syncs paths on existing libraries whose Jellyfin `Locations` do not match (adding missing paths first, then removing stale paths). Triggers a single `/Library/Refresh` at the end when changes are applied.

### Setup

Copy [`.env.sample`](.env.sample) to `jellyfin_tools/.env` and set `JELLYFIN_URL`, `JELLYFIN_API_KEY`, `MEDIA_DIR`, and optional `MEDIA_ALT_DIR` / `JELLYFIN_COLLECTION_TYPE`.

### Usage

Preview changes with `--dry-run` (reads current libraries from Jellyfin without making changes):

```sh
uv run --package jellyfin-tools python jellyfin_tools/create_folders.py --dry-run
```

Apply library creations and path updates:

```sh
uv run --package jellyfin-tools python jellyfin_tools/create_folders.py
```

CLI flags (`--env-file`, `--url`, `--api-key`, `--media-dir`, `--media-alt-dir`, `--collection-type`) override `.env` values.

