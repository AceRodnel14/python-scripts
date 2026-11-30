import argparse
import logging
from pathlib import Path

from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import DataTable, Footer, Header, Static


class DirCompare(App):
    CSS = """
    #table {
        height: 1fr;
        border: solid green;
    }

    #title {
        padding: 1;
        text-style: bold;
    }
    """

    TITLE = "Directory Compare"
    SUB_TITLE = "Side-by-side file comparison"

    def __init__(self, folders: list[Path]) -> None:
        super().__init__()

        # List of folder paths
        self.folders = folders
        self.num_dirs = len(folders)

        # Per-directory folder + file lists
        contents = [list(folder.iterdir()) for folder in folders]
        self.folder_lists = [
            {entry.name for entry in entries if entry.is_dir()} for entries in contents
        ]
        self.file_lists = [
            {entry.name for entry in entries if entry.is_file()} for entries in contents
        ]

        # Merged lists (folders first, then files)
        all_folders = set().union(*self.folder_lists)
        all_files = set().union(*self.file_lists)

        self.merged_folders = sorted(all_folders)
        self.merged_files = sorted(all_files)

    def compose(self) -> ComposeResult:
        yield Header()

        title_text = "\n".join(
            [f"Folder {i + 1}: {path}" for i, path in enumerate(self.folders)]
        )

        yield Vertical(
            Static(title_text, id="title"),
            DataTable(id="table"),
        )

        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#table", DataTable)

        # Dynamic columns
        for i in range(self.num_dirs):
            table.add_column(f"Folder {i + 1}", width=40)

        # --- FOLDERS FIRST ---
        for name in self.merged_folders:
            row = []
            for i in range(self.num_dirs):
                if name in self.folder_lists[i]:
                    row.append(f"[bold blue]{name}/[/bold blue]")
                else:
                    row.append("")
            table.add_row(*row)

        # --- SEPARATOR ROW ---
        sep = "[dim]────────────────────[/dim]"
        table.add_row(*([sep] * self.num_dirs))

        # --- FILES AFTER ---
        for name in self.merged_files:
            row = []
            for i in range(self.num_dirs):
                if name in self.file_lists[i]:
                    row.append(f"[white]{name}[/white]")
                else:
                    row.append("")
            table.add_row(*row)

        table.cursor_type = "row"
        table.show_cursor = False
        table.show_header = True
        table.zebra_stripes = True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare directories in a side-by-side terminal view."
    )
    parser.add_argument(
        "folders", type=Path, nargs="+", help="Two to four directories."
    )
    args = parser.parse_args()
    if not 2 <= len(args.folders) <= 4:
        parser.error("provide two to four directories")

    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    try:
        app = DirCompare([folder.resolve() for folder in args.folders])
    except OSError as exc:
        logging.getLogger(__name__).error("%s", exc)
        return 1
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
