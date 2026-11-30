import json
import logging
import re
from pathlib import Path
from typing import TypedDict

logger = logging.getLogger(__name__)


class FilenamePattern(TypedDict):
    regex: re.Pattern[str]
    group: int
    formats: list[str]


def load_external_patterns() -> list[FilenamePattern]:
    path = Path.cwd() / "pattern.json"
    if not path.exists():
        path = Path(__file__).with_name("pattern.json")
    try:
        with path.open(encoding="utf-8") as handle:
            data = json.load(handle)
        return [
            {
                "regex": re.compile(item["regex"]),
                "group": item.get("group", 1),
                "formats": item["formats"],
            }
            for item in data["patterns"]
        ]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
        logger.warning("Unable to load filename patterns from %s: %s", path, exc)
        return []
