# File organizer

Run with Python 3.11 or newer and uv — either from inside `file_organizer/` (`uv run python ...`) or from the repository root with `--package file-organizer`. Files and folders are handled one level at a time.

## Categorize files

[`categorize_files.py`](categorize_files.py) groups files by the text before the first occurrence of a separator. For example, `Album__001.jpg` belongs to `Album` when the separator is `__`. A move uses the first alphabetically sorted subdirectory whose name contains the group name, or creates `AUTO <group>` if none matches.

```sh
uv run --package file-organizer python file_organizer/categorize_files.py --dir "./inbox" --separator "__"
uv run --package file-organizer python file_organizer/categorize_files.py --dir "./inbox" --separator "__" --create-json "./groups.json" --detailed
uv run --package file-organizer python file_organizer/categorize_files.py --dir "./inbox" --separator "__" --parallel-scan --workers 50 --move
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIR` | Yes | Directory containing files to group. |
| `--separator TEXT` | Yes | Nonempty text that separates the group prefix from the rest of the filename. |
| `--create-json FILE` | No | Write group names and counts to a JSON file. Used in report mode. |
| `--detailed` | No | Include sorted filenames in the JSON report. Use with `--create-json`. |
| `--parallel-scan` | No | Scan filenames in parallel. Moves are sequential. |
| `--workers PERCENT` | No | Percentage of available CPU threads to use with `--parallel-scan`. Defaults to `80`. Use `all` for all available threads. |
| `--move` | No | Show destinations and ask you to type `yes` before moving files. This selects move mode, which skips the JSON report. |
| `-h`, `--help` | No | Show command help. |

## Decategorize files

[`decategorize_files.py`](decategorize_files.py) moves files from immediate subdirectories into their parent. It leaves the subdirectories in place and asks you to type `yes` before making moves. Both file movers reject destination collisions and preserve the files at the conflicting paths.

```sh
uv run --package file-organizer python file_organizer/decategorize_files.py --dir "./inbox" --dry-run
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIR` | Yes | Parent directory that receives the files. |
| `--dry-run` | No | Preview moves and check for collisions without prompting or changing files. |
| `-h`, `--help` | No | Show command help. |

## Delete empty subdirectories

[`delete_empty_subdirs.py`](delete_empty_subdirs.py) lists and removes empty immediate subdirectories. An applied run asks you to type `yes`.

```sh
uv run --package file-organizer python file_organizer/delete_empty_subdirs.py --dir "./inbox" --dry-run
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIR` | Yes | Parent directory to inspect. |
| `--dry-run` | No | List empty subdirectories without prompting or deleting them. |
| `-h`, `--help` | No | Show command help. |

## Mirror subdirectories

[`init_mirror_subdirs.py`](init_mirror_subdirs.py) creates folders in an existing destination using the source’s immediate subdirectory names. It removes obsolete empty folders and preserves folders with contents. The source and destination must be different directories.

```sh
uv run --package file-organizer python file_organizer/init_mirror_subdirs.py --src "./source" --dst "./destination" --dry-run
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--src DIR` | Yes | Existing directory whose immediate subdirectory names provide the mirror layout. |
| `--dst DIR` | Yes | Existing directory where the mirror is created. |
| `--dry-run` | No | Preview which folders would be created or removed. |
| `-h`, `--help` | No | Show command help. |

## Rename subdirectories

[`rename_subdirs.py`](rename_subdirs.py) normalizes the first three space separators to em dashes and strips a trailing `-YYYYMMDD_HHMMSS`. For example, `one two three four five-20260101_120000` becomes `one—two—three—four five`.

```sh
uv run --package file-organizer python file_organizer/rename_subdirs.py --dir "./inbox" --dry-run
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIR` | Yes | Parent directory containing the folders to rename. |
| `--dry-run` | No | Preview renames and check for destination conflicts. |
| `-h`, `--help` | No | Show command help. |
