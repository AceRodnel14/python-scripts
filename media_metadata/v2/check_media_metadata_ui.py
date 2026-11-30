import argparse
import logging
import re
from datetime import datetime

from textual.app import App, ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.reactive import reactive
from textual.widgets import Button, Footer, Header, RichLog, Static, TextArea

# -----------------------------
# Load external pattern.json
# -----------------------------
if __package__:
    from ._patterns import FilenamePattern, load_external_patterns
else:
    from _patterns import FilenamePattern, load_external_patterns


# -----------------------------
# Built-in patterns
# -----------------------------
builtin_patterns: list[FilenamePattern] = [
    {
        "regex": re.compile(r"^(.*)=_=(\d{4}-\d{2}-\d{2}T\d{6}(?:\.\d{3})?Z).*"),
        "group": 2,
        "formats": ["%Y-%m-%dT%H%M%S.%fZ", "%Y-%m-%dT%H%M%SZ"],
    },
    {
        "regex": re.compile(r"^(.*)__(\d{4}-\d{2}-\d{2}T\d{6}(?:\.\d{3})?Z).*"),
        "group": 2,
        "formats": ["%Y-%m-%dT%H%M%S.%fZ", "%Y-%m-%dT%H%M%SZ"],
    },
    {
        "regex": re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}).*"),
        "group": 1,
        "formats": ["%Y-%m-%d %H.%M.%S"],
    },
]

# -----------------------------
# Built-in fallback patterns
# -----------------------------
fallback_space = re.compile(r"^(\d{2})(\d{2})(\d{2})\s+.*")
fallback_dash = re.compile(r"^(\d{2})(\d{2})(\d{2})-.*")


# -----------------------------
# Pattern Matching Logic
# -----------------------------
def test_filename(fname: str, patterns: list[FilenamePattern]) -> tuple[str, str]:
    # Try main patterns
    for pat in patterns:
        m = pat["regex"].match(fname)
        if m:
            ts = m.group(pat["group"])
            return (
                "green",
                (
                    f"{fname}\n"
                    f"[green]--- matched pattern:[/green] {pat['regex'].pattern}\n"
                    f"[green]--- extracted timestamp:[/green] {ts}\n"
                ),
            )

    # Try fallback 1
    m1 = fallback_space.match(fname)
    if m1:
        yy, mm, dd = m1.groups()
        try:
            datetime(int("20" + yy), int(mm), int(dd))
            return (
                "yellow",
                (
                    f"{fname}\n"
                    f"[yellow]--- matched fallback: YYMMDD<space>[/yellow]\n"
                    f"[yellow]--- extracted timestamp:[/yellow] 20{yy}-{mm}-{dd}\n"
                ),
            )
        except ValueError:
            pass

    # Try fallback 2
    m2 = fallback_dash.match(fname)
    if m2:
        yy, mm, dd = m2.groups()
        try:
            datetime(int("20" + yy), int(mm), int(dd))
            return (
                "yellow",
                (
                    f"{fname}\n"
                    f"[yellow]--- matched fallback: YYMMDD-[/yellow]\n"
                    f"[yellow]--- extracted timestamp:[/yellow] 20{yy}-{mm}-{dd}\n"
                ),
            )
        except ValueError:
            pass

    # No match
    return (
        "red",
        (f"{fname}\n[red]--- no pattern matched[/red]\n"),
    )


# -----------------------------
# TUI Application
# -----------------------------
class PatternTester(App):
    CSS = """
    #input_box {
        height: 10;
        border: solid green;
    }

    #scroll_area {
        height: 1fr;
        border: solid blue;
    }

    #output_box {
        padding: 1;
    }
    """

    TITLE = "Pattern Tester"
    SUB_TITLE = "Test filename patterns with pattern.json support"

    output_text: reactive[str] = reactive("")

    def compose(self) -> ComposeResult:
        yield Header()

        yield Vertical(
            Static("Enter filenames (one per line):"),
            TextArea(id="input_box"),
            Button("Check Patterns", id="check_btn"),
            Static("Results:", id="results_label"),
            VerticalScroll(
                RichLog(id="output_box", markup=True, wrap=False),
                id="scroll_area",
            ),
        )

        yield Footer()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "check_btn":
            self.run_pattern_check()

    def run_pattern_check(self) -> None:
        input_box = self.query_one("#input_box", TextArea)
        output_box = self.query_one("#output_box", RichLog)

        filenames = [
            line.strip() for line in input_box.text.split("\n") if line.strip()
        ]

        external = load_external_patterns()
        patterns = external if external else builtin_patterns

        output_box.clear()

        for fname in filenames:
            _, text = test_filename(fname, patterns)
            output_box.write(text)


def main() -> None:
    parser = argparse.ArgumentParser(description="Test metadata filename patterns.")
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    PatternTester().run()


if __name__ == "__main__":
    main()
