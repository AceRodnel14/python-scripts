# Immich tools

## Create subdirectories for albums

[`create_subdirs_for_albums.py`](create_subdirs_for_albums.py) prepares a folder per album for later media uploads. The endpoint must return a JSON array of objects with an `albumName` string, such as `[{"albumName": "Vacation"}]`.

The script fetches and validates the album list before applying changes. It creates the parent directory if needed, keeps existing album folders, and removes obsolete empty folders. Folders with contents are preserved.

Run with Python 3.11 or newer and uv — either from inside `immich_tools/` (`uv run python create_subdirs_for_albums.py ...`) or from the repository root with `--package immich-tools`.

```sh
uv run --package immich-tools python immich_tools/create_subdirs_for_albums.py --dir "./albums" --url "https://immich.example.invalid/albums" --dry-run
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIR` | Yes | Parent directory for the album folders. |
| `--url URL` | Yes | HTTP endpoint that returns the album list. The script accepts the complete endpoint URL as one argument. |
| `--dry-run` | No | Fetch the album list and preview folder changes without creating or removing directories. |
| `-h`, `--help` | No | Show command help. |
