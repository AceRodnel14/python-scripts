#!/usr/bin/env python3
"""
File Lister TUI (Textual)
Deterministic, audit-friendly, non-destructive
"""

import argparse
import logging
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from textual.app import App, ComposeResult
from textual.binding import BindingType
from textual.reactive import reactive
from textual.widgets import DataTable, Footer, Header, Static

# --- Utility functions ---


def iter_files(base_dir: Path, max_depth: int) -> Iterator[Path]:
    stack = [(base_dir, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > max_depth:
            continue

        for entry in current.iterdir():
            if entry.is_file():
                yield entry
            elif entry.is_dir() and not entry.is_symlink():
                stack.append((entry, depth + 1))


def get_file_info(path: Path, sort_mode: str) -> tuple[str, str, float]:
    """
    Return (full_path_str, timestamp_str, timestamp_raw)
    sort_mode: "creation" or "modified"
    """
    stat = path.stat()

    # --------------------------------------------------------
    # Birth time (true creation time)
    # --------------------------------------------------------
    try:
        birth_ts = stat.st_birthtime
    except AttributeError:
        # Filesystem does not support birth time → fallback to mtime
        birth_ts = stat.st_mtime

    # --------------------------------------------------------
    # Modified time
    # --------------------------------------------------------
    modify_ts = stat.st_mtime

    # --------------------------------------------------------
    # Choose timestamp based on sort mode
    # --------------------------------------------------------
    ts = birth_ts if sort_mode == "creation" else modify_ts

    dt = datetime.fromtimestamp(ts)
    ts_str = dt.strftime("%Y-%m-%d %H:%M:%S")

    return str(path), ts_str, ts


# ------------------------------------------------------------
# TUI Application
# ------------------------------------------------------------


class FileListerApp(App):
    CSS_PATH = None

    sort_mode = reactive("creation")
    path_width = reactive(40)  # default width

    BINDINGS: ClassVar[list[BindingType]] = [
        ("^", "jump_top", "Jump to top"),
        ("V", "jump_bottom", "Jump to bottom"),
        ("[", "shrink_path", "Shrink path column"),
        ("]", "expand_path", "Expand path column"),
    ]

    def __init__(self, rows: list[tuple[str, str]], sort_mode: str) -> None:
        super().__init__()
        self.file_rows = rows
        self.sort_mode = sort_mode

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f"Sorting by: {self.sort_mode}", id="sortinfo")
        yield DataTable(id="table")
        yield Footer()

    def on_mount(self) -> None:
        self.build_table()

    # --------------------------------------------------------
    # Table builder (rebuilds when width changes)
    # --------------------------------------------------------

    def build_table(self) -> None:
        table = self.query_one("#table", DataTable)
        table.clear(columns=True)

        # Path column: manually sized
        table.add_column("Path", key="path", width=self.path_width)

        # Timestamp column: fixed width
        table.add_column("Timestamp", key="timestamp", width=19)

        for row in self.file_rows:
            table.add_row(row[0], row[1])

        table.cursor_type = "row"
        table.focus()

    # --------------------------------------------------------
    # Key bindings
    # --------------------------------------------------------

    def action_jump_top(self) -> None:
        table = self.query_one("#table", DataTable)
        if table.row_count > 0:
            table.move_cursor(row=0)

    def action_jump_bottom(self) -> None:
        table = self.query_one("#table", DataTable)
        if table.row_count > 0:
            table.move_cursor(row=table.row_count - 1)

    def action_shrink_path(self) -> None:
        self.path_width = max(10, self.path_width - 5)
        self.build_table()

    def action_expand_path(self) -> None:
        self.path_width = min(500, self.path_width + 5)
        self.build_table()


# ------------------------------------------------------------
# CLI + Main
# ------------------------------------------------------------


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    logger = logging.getLogger(__name__)
    parser = argparse.ArgumentParser(
        description="List files recursively and display in a Textual TUI table."
    )

    parser.add_argument("--dir", required=True, help="Directory to scan.")
    parser.add_argument(
        "-n", type=int, default=1, help="Recursion depth (1 = current folder only)."
    )
    parser.add_argument(
        "--creation", action="store_true", help="Sort by creation date (default)."
    )
    parser.add_argument(
        "--modified", action="store_true", help="Sort by modified date."
    )

    args = parser.parse_args()

    base_dir = Path(args.dir).expanduser().resolve()
    if not base_dir.is_dir():
        logger.error("Directory does not exist: %s", base_dir)
        return 1

    sort_mode = "modified" if args.modified else "creation"

    logger.info("Scanning %s (depth %d, sort by %s)", base_dir, args.n, sort_mode)
    try:
        rows = [
            get_file_info(file, sort_mode)
            for file in iter_files(base_dir, max(args.n - 1, 0))
        ]
    except OSError as exc:
        logger.error("%s", exc)
        return 1
    logger.info("Total files: %d", len(rows))

    rows.sort(key=lambda x: x[2])
    display_rows = [(r[0], r[1]) for r in rows]

    app = FileListerApp(display_rows, sort_mode)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
