"""Keep the v1 positional command line using the maintained WEBP converter."""

import argparse
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Find WEBP files that use another extension."
    )
    parser.add_argument("directories", help="Comma-separated directories to scan.")
    parser.add_argument("--exiftool", help="Path to the ExifTool executable.")
    args = parser.parse_args()
    script = Path(__file__).resolve().parents[1] / "v2" / "convert_jpg_to_webp.py"
    command = [sys.executable, str(script), "--dir", args.directories]
    if args.exiftool:
        command.extend(["--exiftool", args.exiftool])
    return subprocess.call(command)


if __name__ == "__main__":
    raise SystemExit(main())
