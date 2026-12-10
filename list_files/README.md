# List files

These tools display file listings in a Textual terminal UI. Dependencies are declared in [`pyproject.toml`](pyproject.toml). Run from inside `list_files/` (`uv run python ...`) or from the repository root with `--package list-files`.

## List files by date

[`list_files_by_date.py`](list_files_by_date.py) scans a directory and sorts files from oldest to newest. Creation sorting uses the modification time when the filesystem lacks a creation timestamp.

```sh
uv run --package list-files python list_files/list_files_by_date.py --dir "./photos"
uv run --package list-files python list_files/list_files_by_date.py --dir "./photos" -n 3 --modified
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `--dir DIR` | Yes | Directory to scan. |
| `-n DEPTH` | No | Recursion depth. The default `1` scans the selected directory only. `2` includes its immediate subdirectories. |
| `--creation` | No | Sort by creation time. This is the default. |
| `--modified` | No | Sort by modification time. Takes precedence if both sort flags are supplied. |
| `-h`, `--help` | No | Show command help. |

Use `^` and `V` to jump to the top or bottom. Use `[` and `]` to shrink or expand the path column.

## List files side by side

[`list_files_side_by_side.py`](list_files_side_by_side.py) compares names across two to four directories. Each input gets a column. The view lists immediate folders first, then files, with names sorted alphabetically.

```sh
uv run --package list-files python list_files/list_files_side_by_side.py "./source" "./backup"
```

| Argument | Required | Behavior |
| --- | --- | --- |
| `DIR1 DIR2 [DIR3 [DIR4]]` | Yes | Two to four positional directory paths, separated by spaces. The comparison uses the immediate contents of each directory. |
| `-h`, `--help` | No | Show command help. |
