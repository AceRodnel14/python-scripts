"""Match .srt subtitle files to videos in a Jellyfin media library and move them."""

from __future__ import annotations

import argparse
import errno
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".3gp",
        ".avi",
        ".flv",
        ".m2ts",
        ".m4v",
        ".mkv",
        ".mov",
        ".mp4",
        ".mpeg",
        ".mpg",
        ".ogv",
        ".rmvb",
        ".ts",
        ".vob",
        ".webm",
        ".wmv",
    }
)

# Common Jellyfin external subtitle modifiers that may appear next to the language code.
SUBTITLE_FLAGS: frozenset[str] = frozenset({"cc", "default", "forced", "hi", "sdh"})

# ISO 639-1 (2-letter), common ISO 639-2/B/T (3-letter), and full language names.
LANGUAGE_CODES: frozenset[str] = frozenset(
    {
        # ISO 639-1
        "aa",
        "ab",
        "af",
        "ak",
        "am",
        "an",
        "ar",
        "as",
        "av",
        "ay",
        "az",
        "ba",
        "be",
        "bg",
        "bh",
        "bi",
        "bm",
        "bn",
        "bo",
        "br",
        "bs",
        "ca",
        "ce",
        "ch",
        "co",
        "cr",
        "cs",
        "cu",
        "cv",
        "cy",
        "da",
        "de",
        "dv",
        "dz",
        "ee",
        "el",
        "en",
        "eo",
        "es",
        "et",
        "eu",
        "fa",
        "ff",
        "fi",
        "fj",
        "fo",
        "fr",
        "fy",
        "ga",
        "gd",
        "gl",
        "gn",
        "gu",
        "gv",
        "ha",
        "he",
        "hi",
        "ho",
        "hr",
        "ht",
        "hu",
        "hy",
        "hz",
        "ia",
        "id",
        "ie",
        "ig",
        "ii",
        "ik",
        "io",
        "is",
        "it",
        "iu",
        "ja",
        "jv",
        "ka",
        "kg",
        "ki",
        "kj",
        "kk",
        "kl",
        "km",
        "kn",
        "ko",
        "kr",
        "ks",
        "ku",
        "kv",
        "kw",
        "ky",
        "la",
        "lb",
        "lg",
        "li",
        "ln",
        "lo",
        "lt",
        "lu",
        "lv",
        "mg",
        "mh",
        "mi",
        "mk",
        "ml",
        "mn",
        "mr",
        "ms",
        "mt",
        "my",
        "na",
        "nb",
        "nd",
        "ne",
        "ng",
        "nl",
        "nn",
        "no",
        "nr",
        "nv",
        "ny",
        "oc",
        "oj",
        "om",
        "or",
        "os",
        "pa",
        "pb",
        "pi",
        "pl",
        "ps",
        "pt",
        "qu",
        "rm",
        "rn",
        "ro",
        "ru",
        "rw",
        "sa",
        "sc",
        "sd",
        "se",
        "sg",
        "si",
        "sk",
        "sl",
        "sm",
        "sn",
        "so",
        "sq",
        "sr",
        "ss",
        "st",
        "su",
        "sv",
        "sw",
        "ta",
        "te",
        "tg",
        "th",
        "ti",
        "tk",
        "tl",
        "tn",
        "to",
        "tr",
        "ts",
        "tt",
        "tw",
        "ty",
        "ug",
        "uk",
        "ur",
        "uz",
        "ve",
        "vi",
        "vo",
        "wa",
        "wo",
        "xh",
        "yi",
        "yo",
        "za",
        "zh",
        "zu",
        # Common ISO 639-2 / Jellyfin 3-letter codes
        "ara",
        "ben",
        "bul",
        "cat",
        "ces",
        "chi",
        "cze",
        "dan",
        "deu",
        "dut",
        "ell",
        "eng",
        "est",
        "fas",
        "fil",
        "fin",
        "fra",
        "fre",
        "ger",
        "gre",
        "heb",
        "hin",
        "hrv",
        "hun",
        "ind",
        "ita",
        "jpn",
        "kor",
        "lav",
        "lit",
        "may",
        "msa",
        "nld",
        "nob",
        "nor",
        "per",
        "pob",
        "pol",
        "por",
        "ron",
        "rum",
        "rus",
        "slk",
        "slo",
        "slv",
        "spa",
        "srp",
        "swe",
        "tam",
        "tel",
        "tgl",
        "tha",
        "tur",
        "ukr",
        "und",
        "urd",
        "vie",
        "zho",
        # Common full language names
        "arabic",
        "chinese",
        "danish",
        "dutch",
        "english",
        "filipino",
        "finnish",
        "french",
        "german",
        "greek",
        "hebrew",
        "hindi",
        "hungarian",
        "indonesian",
        "italian",
        "japanese",
        "korean",
        "malay",
        "norwegian",
        "polish",
        "portuguese",
        "romanian",
        "russian",
        "spanish",
        "swedish",
        "tagalog",
        "thai",
        "turkish",
        "ukrainian",
        "vietnamese",
    }
)

_LOCALE_TAG_RE = re.compile(
    r"^([a-z]{2,3})[-_](?:[a-z]{2}|[a-z]{4}|\d{3})$", re.IGNORECASE
)


@dataclass(frozen=True)
class SubtitlePlanItem:
    source: Path
    search_name: str
    status: str  # move | unmatched | ambiguous | conflict | already_in_place
    matched_video: Path | None = None
    destination: Path | None = None
    candidates: tuple[Path, ...] = ()
    detail: str = ""


def _is_language_token(token: str) -> bool:
    lower = token.lower()
    if lower in LANGUAGE_CODES:
        return True
    match = _LOCALE_TAG_RE.fullmatch(lower)
    return bool(match and match.group(1) in LANGUAGE_CODES)


def extract_media_search_name(subtitle_path: Path) -> str:
    """Return the media search name from an .srt filename, ignoring language/flag tags.

    Examples:
        ``zootopia.srt`` -> ``zootopia``
        ``zootopiablablabla.en.srt`` -> ``zootopiablablabla``
        ``Movie.2025.en-US.forced.srt`` -> ``Movie.2025``
    """
    name = subtitle_path.name
    if name.lower().endswith(".srt"):
        stem = name[:-4]
    else:
        stem = subtitle_path.stem

    language_stripped = False
    while "." in stem:
        prefix, tail = stem.rsplit(".", 1)
        if not prefix or not tail:
            break
        lower_tail = tail.lower()
        if lower_tail in SUBTITLE_FLAGS:
            stem = prefix
            continue
        if not language_stripped and _is_language_token(tail):
            stem = prefix
            language_stripped = True
            continue
        break
    return stem


def collect_subtitles(sub_dir: Path) -> list[Path]:
    """Return all direct .srt files in sub_dir sorted by name."""
    if not sub_dir.is_dir():
        raise FileNotFoundError(f"Subtitle directory not found: {sub_dir}")
    return sorted(
        (
            entry
            for entry in sub_dir.iterdir()
            if entry.is_file() and entry.suffix.lower() == ".srt"
        ),
        key=lambda path: path.name.lower(),
    )


def collect_videos(media_dir: Path) -> list[Path]:
    """Recursively return all video files inside media_dir sorted by relative path."""
    if not media_dir.is_dir():
        raise FileNotFoundError(f"Media directory not found: {media_dir}")
    videos: list[Path] = []
    for root, dirs, files in os.walk(media_dir):
        dirs.sort(key=str.lower)
        root_path = Path(root)
        for filename in sorted(files, key=str.lower):
            candidate = root_path / filename
            if candidate.suffix.lower() in VIDEO_EXTENSIONS and candidate.is_file():
                videos.append(candidate)
    return videos


def find_matching_videos(search_name: str, videos: Sequence[Path]) -> list[Path]:
    """Find videos matching search_name (exact stem match first, then substring contains)."""
    needle = search_name.casefold()
    if not needle:
        return []
    exact = [video for video in videos if video.stem.casefold() == needle]
    if exact:
        return exact
    return [video for video in videos if needle in video.stem.casefold()]


def plan_subtitle_moves(sub_dir: Path, media_dir: Path) -> list[SubtitlePlanItem]:
    """Plan subtitle moves from sub_dir into matching directories inside media_dir."""
    subtitles = collect_subtitles(sub_dir)
    videos = collect_videos(media_dir)
    planned_destinations: set[Path] = set()
    plan: list[SubtitlePlanItem] = []

    for subtitle in subtitles:
        search_name = extract_media_search_name(subtitle)
        matches = find_matching_videos(search_name, videos)
        if not matches:
            plan.append(
                SubtitlePlanItem(
                    source=subtitle,
                    search_name=search_name,
                    status="unmatched",
                )
            )
            continue

        if len(matches) > 1:
            plan.append(
                SubtitlePlanItem(
                    source=subtitle,
                    search_name=search_name,
                    status="ambiguous",
                    candidates=tuple(matches),
                )
            )
            continue

        matched_video = matches[0]
        destination = matched_video.parent / subtitle.name
        resolved_source = subtitle.resolve()
        resolved_dest = destination.parent.resolve() / destination.name

        if resolved_source == resolved_dest:
            plan.append(
                SubtitlePlanItem(
                    source=subtitle,
                    search_name=search_name,
                    status="already_in_place",
                    matched_video=matched_video,
                    destination=destination,
                )
            )
            continue

        if os.path.lexists(destination) or resolved_dest in planned_destinations:
            detail = (
                "destination already exists"
                if os.path.lexists(destination)
                else "another subtitle targets the same destination"
            )
            plan.append(
                SubtitlePlanItem(
                    source=subtitle,
                    search_name=search_name,
                    status="conflict",
                    matched_video=matched_video,
                    destination=destination,
                    detail=detail,
                )
            )
            continue

        planned_destinations.add(resolved_dest)
        plan.append(
            SubtitlePlanItem(
                source=subtitle,
                search_name=search_name,
                status="move",
                matched_video=matched_video,
                destination=destination,
            )
        )

    return plan


def _publish(source: Path, destination: Path) -> None:
    if os.name == "nt":
        source.rename(destination)
    else:
        destination.hardlink_to(source)


def move_without_replacing(source: Path, destination: Path) -> None:
    """Move source to destination without overwriting an existing destination."""
    original = source.lstat()
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    else:
        try:
            _publish(source, destination)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
                staged = Path(directory) / "file"
                shutil.copy2(source, staged)
                _publish(staged, destination)
        else:
            if os.name == "nt":
                return

    try:
        current = source.lstat()
    except FileNotFoundError:
        return
    if not os.path.samestat(original, current):
        raise OSError(f"Source changed during the move: {source}")
    source.unlink(missing_ok=True)


def format_plan_report(
    plan: Sequence[SubtitlePlanItem],
    *,
    dry_run: bool,
    failed: Sequence[tuple[SubtitlePlanItem, str]] = (),
) -> str:
    """Format a concise bulleted report of planned or completed subtitle moves."""
    moves = [item for item in plan if item.status == "move"]
    failed_sources = {item.source for item, _ in failed}
    succeeded_moves = [item for item in moves if item.source not in failed_sources]
    unmatched = [item for item in plan if item.status == "unmatched"]
    ambiguous = [item for item in plan if item.status == "ambiguous"]
    conflicts = [item for item in plan if item.status == "conflict"]
    already_in_place = [item for item in plan if item.status == "already_in_place"]

    lines: list[str] = []

    if not plan:
        return "No .srt files found in subtitle directory."

    if succeeded_moves:
        heading = (
            f"[DRY RUN] Would move ({len(succeeded_moves)}):"
            if dry_run
            else f"Moved ({len(succeeded_moves)}):"
        )
        lines.append(heading)
        for item in succeeded_moves:
            assert item.destination is not None and item.matched_video is not None
            lines.append(f"- {item.source.name}")
            lines.append(f"    -> {item.destination.parent}")
            lines.append(
                f'    matched: {item.matched_video.name} (search: "{item.search_name}")'
            )

    if failed:
        lines.append(f"Failed ({len(failed)}):")
        for item, err in failed:
            target = item.destination.parent if item.destination else "?"
            lines.append(f"- {item.source.name} -> {target}: {err}")

    if unmatched:
        lines.append(f"Skipped - no matching video ({len(unmatched)}):")
        for item in unmatched:
            lines.append(f'- {item.source.name} (search: "{item.search_name}")')

    if ambiguous:
        lines.append(f"Skipped - multiple matching videos ({len(ambiguous)}):")
        for item in ambiguous:
            lines.append(f'- {item.source.name} (search: "{item.search_name}")')
            for candidate in item.candidates:
                lines.append(f"    * {candidate}")

    if conflicts:
        lines.append(f"Skipped - destination conflict ({len(conflicts)}):")
        for item in conflicts:
            assert item.destination is not None and item.matched_video is not None
            lines.append(
                f"- {item.source.name} -> {item.destination} "
                f"({item.detail}; matched: {item.matched_video.name})"
            )

    if already_in_place:
        lines.append(
            f"Skipped - already in target directory ({len(already_in_place)}):"
        )
        for item in already_in_place:
            assert item.destination is not None
            lines.append(f"- {item.source.name} ({item.destination.parent})")

    action_label = "to move" if dry_run else "moved"
    summary_parts = [f"{len(succeeded_moves)} {action_label}"]
    if failed:
        summary_parts.append(f"{len(failed)} failed")
    if unmatched:
        summary_parts.append(f"{len(unmatched)} unmatched")
    if ambiguous:
        summary_parts.append(f"{len(ambiguous)} ambiguous")
    if conflicts:
        summary_parts.append(f"{len(conflicts)} conflict")
    if already_in_place:
        summary_parts.append(f"{len(already_in_place)} already in place")
    suffix = " (dry run - no files moved)" if dry_run else ""
    lines.append(f"Summary: {', '.join(summary_parts)}{suffix}.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Match .srt subtitle files in --sub-dir to videos under --media-dir "
            "(recursively, ignoring language suffixes) and move them beside each video."
        )
    )
    parser.add_argument(
        "--sub-dir",
        required=True,
        type=Path,
        help="Directory containing .srt subtitle files.",
    )
    parser.add_argument(
        "--media-dir",
        required=True,
        type=Path,
        help="Root media directory to search recursively for matching video files.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview where each .srt file would be moved without modifying files.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    try:
        plan = plan_subtitle_moves(args.sub_dir, args.media_dir)
    except OSError as exc:
        logger.error("%s", exc)
        return 1

    failed: list[tuple[SubtitlePlanItem, str]] = []
    if not args.dry_run:
        for item in plan:
            if item.status != "move" or item.destination is None:
                continue
            try:
                move_without_replacing(item.source, item.destination)
            except OSError as exc:
                logger.error(
                    "Failed to move %s -> %s: %s", item.source, item.destination, exc
                )
                failed.append((item, str(exc)))

    print(format_plan_report(plan, dry_run=args.dry_run, failed=failed))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
