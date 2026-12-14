#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.64.1"]
# ///
"""Download photos and videos from X posts with Media Downloader in visible Chrome."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit

if __package__:
    from . import ig_posts_auto as media_downloader
    from . import profile_scan
    from .extension_settings import (
        add_reload_argument,
        extension_directory,
        verify_media_downloader_extension,
    )
else:
    import ig_posts_auto as media_downloader
    import profile_scan
    from extension_settings import (
        add_reload_argument,
        extension_directory,
        verify_media_downloader_extension,
    )

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_LOG_FILE = SCRIPT_DIR / "twitter_posts_auto.log"
DEFAULT_SUMMARY_FILE = SCRIPT_DIR / "twitter_posts_auto_summary.txt"
DEFAULT_PORT = 9223
DEFAULT_PROFILE = Path.home() / ".mediadownloader-x-chrome-profile"
DEFAULT_EXTENSION = Path.home() / "chrome-extensions/media-downloader"
browser_log = logging.getLogger("twitter_posts_auto.browser")


def configure_logging(
    log_file: Path,
    *,
    verbose: bool = False,
    console: bool = True,
    append: bool = False,
) -> None:
    """Configure terminal + session log file matching the IG automation scripts."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")

    file_handler = logging.FileHandler(
        log_file, mode="a" if append else "w", encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)

    stream_handler: logging.Handler | None = None
    if console:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
        stream_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.DEBUG)
    root.addHandler(file_handler)
    if stream_handler is not None:
        root.addHandler(stream_handler)

    browser_log.handlers.clear()
    browser_log.setLevel(logging.DEBUG)
    browser_log.propagate = False
    browser_log.addHandler(file_handler)
    if stream_handler is not None and verbose:
        browser_log.addHandler(stream_handler)


X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
ORIGIN = "https://x.com"
HANDLE = r"[a-zA-Z0-9_]{1,15}"
PROFILE_PATH = re.compile(rf"/({HANDLE})(?:/media)?/?")
HISTORY_PATH = re.compile(r"/i/history/?", re.IGNORECASE)
HISTORY_URL = f"{ORIGIN}/i/history"
SEARCH_PATH = re.compile(r"/search/?", re.IGNORECASE)
POST_PATH = re.compile(
    rf"/({HANDLE})/status/([0-9]+)(?:/(photo|video)/([1-9][0-9]*))?/?"
)
NON_PROFILE_PATHS = {
    "compose",
    "explore",
    "home",
    "i",
    "login",
    "messages",
    "notifications",
    "search",
    "settings",
    "signup",
}
LOGIN_URL = re.compile(
    r"^https://(?:www\.)?(?:x|twitter)\.com/(?:i/(?:flow/login|jf/onboarding/web)|login)(?:[/?#]|$)"
)
POST_BUTTON = '.md-download-btn[data-md-kind="post"]'
TILE_BUTTON = '.md-download-btn[data-md-kind="tile"]'
TIMELINE_POST = f"main article:has({POST_BUTTON})"
MEDIA_TYPES = {"both": None, "photos": "photo", "videos": "video"}
SCROLL_WAIT_SECONDS = 10
MAIN_POST = 'article[tabindex="-1"], [tabindex="-1"] > article'
MEDIA_LINK = (
    'a[href*="/status/"][href*="/photo/"], a[href*="/status/"][href*="/video/"]'
)
VIEWER_BUTTON = '.md-download-btn[data-md-kind="viewer"]:visible'
ScrollItem = TypeVar("ScrollItem")

TIMELINE_MEDIA = r"""(articles, mediaSelector) => articles.map(article => {
    // X also uses placementTracking inside ordinary video players.
    const promoted = article.closest('[data-testid="placementTracking"]') ||
        article.querySelector('[data-testid="promotedIndicator"], [aria-label="Ad" i], [aria-label="Promoted" i]');
    if (promoted) return [null, [], null, null, []];

    const postId = link => link?.pathname.match(/\/status\/([0-9]+)(?:\/|$)/)?.[1];
    const reply = article.querySelector('[data-engagement-action="reply"] a[href]');
    const timestamp = article.querySelector('a[href*="/status/"]:has(time)');
    const analytics = article.querySelector('a[href$="/analytics"]');
    const canonical = [...article.querySelectorAll('a[href*="/status/"]')].find(
        link => /^\/[^/]+\/status\/\d+\/?$/.test(link.pathname)
    );
    const id = (reply && new URL(reply.href).searchParams.get('in_reply_to')) ||
        postId(timestamp) || postId(analytics) || postId(canonical);
    const inPreview = node => node.closest('[data-testid="quoteTweet"], [data-testid="card.wrapper"]');
    const mediaLinks = [...article.querySelectorAll(mediaSelector)].filter(link =>
        postId(link) === id && !inPreview(link)
    );
    const mediaLinkSet = new Set(mediaLinks);
    const videoNodes = [...article.querySelectorAll('video, [data-testid="videoPlayer"]')]
        .filter(video =>
            !inPreview(video) &&
            !video.parentElement?.closest('[data-testid="videoPlayer"]') &&
            ![...mediaLinkSet].some(link => link.contains(video) || video.contains(link))
        );
    const mainVideo = videoNodes.length > 0;
    const baseSource = mediaLinks[0] || timestamp || analytics || canonical;
    const baseMatch = baseSource?.pathname.match(/^(\/[^/]+\/status\/[0-9]+)(?:\/|$)/);
    const baseUrl = baseMatch && baseMatch[1].endsWith('/' + id)
        ? `${location.origin}${baseMatch[1]}`
        : null;
    const postLink = mediaLinks[0] ||
        (mainVideo && postId(canonical) === id && canonical) ||
        (mainVideo && baseUrl ? { pathname: baseMatch[1], href: baseUrl } : null);
    if (!postLink) return [id, [], null, null, []];
    const mediaNodes = [...article.querySelectorAll(`${mediaSelector}, video, [data-testid="videoPlayer"]`)]
        .filter(node => mediaLinkSet.has(node) || videoNodes.includes(node));
    const usedSlots = new Set();
    for (const link of mediaLinks) {
        const slot = link.pathname.match(/\/(?:photo|video)\/([1-9][0-9]*)\/?$/);
        if (slot) usedSlots.add(Number(slot[1]));
    }
    const resolvedLinks = [];
    let nextSlot = 1;
    for (const node of mediaNodes) {
        if (mediaLinkSet.has(node)) {
            resolvedLinks.push(node.href);
        } else if (baseUrl) {
            while (usedSlots.has(nextSlot)) nextSlot++;
            usedSlots.add(nextSlot);
            resolvedLinks.push(`${baseUrl}/video/${nextSlot}`);
            nextSlot++;
        }
    }
    const kinds = new Set(resolvedLinks.map(href => {
        try { return new URL(href).pathname.includes('/video/') ? 'video' : 'photo'; }
        catch { return 'photo'; }
    }));
    if (mainVideo) kinds.add('video');

    const authorPath = postLink.pathname.split('/status/')[0].toLowerCase();
    const author = [...article.querySelectorAll('a[href]')].find(
        link => link.pathname.toLowerCase() === authorPath
    );
    const isRepostLabel = node => {
        const label = node.textContent.trim();
        return label.length <= 120 && /(?:\b(?:reposted|retweeted)$|^(?:reposted|retweeted) by\b)/i.test(label);
    };
    const social = article.querySelector('[data-testid="socialContext"]');
    const beforeAuthor = node => author && !node.contains(author) &&
        Boolean(node.compareDocumentPosition(author) & Node.DOCUMENT_POSITION_FOLLOWING);
    // X renders the repost attribution before the original author's profile link.
    const preceding = article.previousElementSibling;
    const labels = [...article.querySelectorAll('a, span')];
    if (preceding && !preceding.querySelector('article') && !preceding.matches('article')) {
        labels.unshift(preceding, ...preceding.querySelectorAll('a, span'));
    }
    const repost = social && isRepostLabel(social) ? social :
        labels.find(node => beforeAuthor(node) && isRepostLabel(node));
    const reposter = repost && (repost.closest('a[href]') || repost.querySelector('a[href]'));
    return [id, resolvedLinks, repost ? (reposter?.href || '') : null, postLink.href, [...kinds]];
})"""

CONVERSATION_CELLS = r"""(mediaSelector) => {
    const cells = [...document.querySelectorAll('main [data-testid="cellInnerDiv"]')];
    const items = [];
    const postId = link => link?.pathname.match(/\/status\/([0-9]+)(?:\/|$)/)?.[1] || null;
    const postAuthor = link => link?.pathname.match(/^\/([a-zA-Z0-9_]{1,15})\/status\/[0-9]+(?:\/|$)/)?.[1] || null;
    const isStopSection = cell => {
        if (cell.querySelector('article')) return false;
        const text = (cell.innerText || '').trim();
        return /^(?:discover more|more replies|relevant people|who to follow)$/i.test(text);
    };
    const avatarColumn = avatar => {
        let col = avatar.parentElement;
        for (let depth = 0; depth < 3 && col?.parentElement; depth++) {
            const parentRect = col.parentElement.getBoundingClientRect();
            if (parentRect.width > 0 && parentRect.width <= 80) {
                col = col.parentElement;
            } else {
                break;
            }
        }
        return col;
    };
    const hasConnector = (article, direction) => {
        const avatar = article.querySelector('[data-testid="Tweet-User-Avatar"]');
        if (!avatar) return false;
        const col = avatarColumn(avatar);
        if (!col) return false;
        const avatarRect = avatar.getBoundingClientRect();
        for (const el of col.querySelectorAll('div')) {
            if (el === avatar || avatar.contains(el)) continue;
            const rect = el.getBoundingClientRect();
            if (rect.width < 1 || rect.width > 4 || rect.height < 8) continue;
            if (direction === 'below' && rect.top >= avatarRect.bottom - 4) return true;
            if (direction === 'above' && rect.bottom <= avatarRect.top + 4) return true;
        }
        return false;
    };

    for (const cell of cells) {
        if (isStopSection(cell)) {
            items.push({ kind: 'stop' });
            break;
        }
        const article = cell.querySelector('article');
        if (!article) {
            const rect = cell.getBoundingClientRect();
            const text = (cell.innerText || '').trim();
            if (text || rect.height > 1) {
                items.push({ kind: 'separator' });
            }
            continue;
        }
        const promoted = article.closest('[data-testid="placementTracking"]') ||
            article.querySelector('[data-testid="promotedIndicator"], [aria-label="Ad" i], [aria-label="Promoted" i]');
        if (promoted) {
            items.push({ kind: 'separator' });
            continue;
        }
        const reply = article.querySelector('[data-engagement-action="reply"] a[href]');
        const timestamp = article.querySelector('a[href*="/status/"]:has(time)');
        const analytics = article.querySelector('a[href$="/analytics"]');
        const canonical = [...article.querySelectorAll('a[href*="/status/"]')].find(
            link => /^\/[^/]+\/status\/\d+\/?$/.test(link.pathname)
        );
        const id = (reply && new URL(reply.href).searchParams.get('in_reply_to')) ||
            postId(timestamp) || postId(analytics) || postId(canonical);
        const statusLink = [timestamp, canonical, analytics, ...article.querySelectorAll('a[href*="/status/"]')]
            .find(link => link && postId(link) === id && postAuthor(link));
        const author = postAuthor(statusLink);
        const inPreview = node => node.closest('[data-testid="quoteTweet"], [data-testid="card.wrapper"]');
        const mediaLinks = [...article.querySelectorAll(mediaSelector)].filter(link =>
            postId(link) === id && !inPreview(link)
        );
        const mediaLinkSet = new Set(mediaLinks);
        const videoNodes = [...article.querySelectorAll('video, [data-testid="videoPlayer"]')]
            .filter(video =>
                !inPreview(video) &&
                !video.parentElement?.closest('[data-testid="videoPlayer"]') &&
                ![...mediaLinkSet].some(link => link.contains(video) || video.contains(link))
            );
        const mainVideo = videoNodes.length > 0;
        const baseUrl = author && id ? `${location.origin}/${author}/status/${id}` : null;
        const mediaNodes = [...article.querySelectorAll(`${mediaSelector}, video, [data-testid="videoPlayer"]`)]
            .filter(node => mediaLinkSet.has(node) || videoNodes.includes(node));
        const usedSlots = new Set();
        for (const link of mediaLinks) {
            const slot = link.pathname.match(/\/(?:photo|video)\/([1-9][0-9]*)\/?$/);
            if (slot) usedSlots.add(Number(slot[1]));
        }
        const resolvedLinks = [];
        let nextSlot = 1;
        for (const node of mediaNodes) {
            if (mediaLinkSet.has(node)) {
                resolvedLinks.push(node.href);
            } else if (baseUrl) {
                while (usedSlots.has(nextSlot)) nextSlot++;
                usedSlots.add(nextSlot);
                resolvedLinks.push(`${baseUrl}/video/${nextSlot}`);
                nextSlot++;
            }
        }
        const kinds = new Set(resolvedLinks.map(href => {
            try { return new URL(href).pathname.includes('/video/') ? 'video' : 'photo'; }
            catch { return 'photo'; }
        }));
        if (mainVideo) kinds.add('video');
        const isMain = article.matches('article[tabindex="-1"]') || Boolean(article.closest('[tabindex="-1"]'));
        items.push({
            kind: 'post',
            id,
            author,
            isMain,
            media: resolvedLinks,
            kinds: [...kinds],
            connectsBelow: hasConnector(article, 'below'),
            connectsAbove: hasConnector(article, 'above'),
        });
    }
    return items;
}"""
MAX_THREAD_ROOT_HOPS = 15
MAX_THREAD_POSTS = 200
THREAD_REPLY_SCROLLS = 2


class SignInRequired(RuntimeError):
    """The browser is waiting for a manual X sign-in."""


class UnconfirmedDownload(RuntimeError):
    """The extension may still be saving a batch."""


@dataclass(frozen=True)
class PostTarget:
    url: str
    attachments: tuple[str, ...] = ()
    kind: str | None = None
    tile: str | None = None
    kinds: tuple[str, ...] = ()


@dataclass(frozen=True)
class ThreadCell:
    kind: str  # "post" | "separator" | "stop"
    post_id: str | None = None
    author: str | None = None
    is_main: bool = False
    media: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    connects_below: bool = False
    connects_above: bool = False


PACING_ARGUMENTS = {
    "batch_size": "posts to attempt per batch",
    "item_delay_min": "minimum seconds between download attempts",
    "item_delay_max": "maximum seconds between download attempts",
    "delay_min": "minimum minutes between post batches",
    "delay_max": "maximum minutes between post batches",
}


@dataclass(frozen=True)
class DownloadPacing:
    batch_size: int = 5
    item_delay_min: int = 5
    item_delay_max: int = 30
    delay_min: int = 5
    delay_max: int = 10

    def __post_init__(self) -> None:
        if self.batch_size < 1:
            raise ValueError("Posts per batch must be at least 1.")
        if not 0 <= self.item_delay_min <= self.item_delay_max:
            raise ValueError(
                "Download delay must satisfy 0 ≤ minimum ≤ maximum seconds."
            )
        if not 0 <= self.delay_min <= self.delay_max:
            raise ValueError("Batch delay must satisfy 0 ≤ minimum ≤ maximum minutes.")

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> DownloadPacing:
        return cls(
            **{
                name: (
                    getattr(DEFAULT_PACING, name)
                    if getattr(args, name) is None
                    else getattr(args, name)
                )
                for name in PACING_ARGUMENTS
            }
        )

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str],
        args: argparse.Namespace | None = None,
    ) -> DownloadPacing:
        overrides = (
            {name: getattr(args, name) for name in PACING_ARGUMENTS}
            if args is not None
            else None
        )
        resolved = profile_scan.resolve_pacing_values(
            "X",
            env,
            defaults={name: getattr(DEFAULT_PACING, name) for name in PACING_ARGUMENTS},
            overrides=overrides,
        )
        return cls(
            batch_size=int(resolved["batch_size"]),  # type: ignore[arg-type]
            item_delay_min=int(resolved["item_delay_min"]),  # type: ignore[arg-type]
            item_delay_max=int(resolved["item_delay_max"]),  # type: ignore[arg-type]
            delay_min=int(resolved["delay_min"]),  # type: ignore[arg-type]
            delay_max=int(resolved["delay_max"]),  # type: ignore[arg-type]
        )

    def to_env_updates(self) -> dict[str, str]:
        return profile_scan.pacing_env_updates(
            "X",
            batch_size=self.batch_size,
            item_delay_min=self.item_delay_min,
            item_delay_max=self.item_delay_max,
            delay_min=self.delay_min,
            delay_max=self.delay_max,
        )


DEFAULT_PACING = DownloadPacing()


def add_pacing_arguments(parser: argparse.ArgumentParser) -> None:
    for name, description in PACING_ARGUMENTS.items():
        default = getattr(DEFAULT_PACING, name)
        env_key = f"X_{name.upper()}"
        parser.add_argument(
            f"--{name.replace('_', '-')}",
            type=int,
            default=None,
            help=f"{description} (overrides {env_key} in .env; default {default})",
        )


def add_media_arguments(parser: argparse.ArgumentParser) -> None:
    profile_scan.add_scan_mode(parser)
    parser.add_argument(
        "--scan-source",
        choices=("posts", "media"),
        default="posts",
        help="stream the Posts timeline or scan the Media views in order",
    )
    parser.add_argument(
        "--media-type",
        choices=MEDIA_TYPES,
        default="both",
        help="choose which native attachments to save",
    )


@dataclass
class RunProgress:
    url: str
    path: Path | None = None
    saved: int = 0
    saved_posts: int = 0
    saved_post_ids: set[str] = field(default_factory=set)
    expected: int = 0
    attempted: int = 0
    skipped: int = 0
    warnings: int = 0
    failures: int = 0
    mismatches: int = 0
    first_saved_post: str | None = None
    last_saved_post: str | None = None
    results: list[str] = field(default_factory=list)
    scope: str = ""
    unfinished: set[tuple[str, str | None]] = field(default_factory=set)
    total_posts: int | None = None
    batch_size: int | None = None
    started_at: float = field(default_factory=time.monotonic)
    finalized: bool = False

    def counts(self) -> str:
        return (
            f"Saved {self.saved} media file(s) from {self.attempted} attempted post(s), "
            f"skipped {self.skipped} completed post(s), {self.failures} failure(s)."
        )

    def update(self, status: str, detail: str = "") -> None:
        if status.lower() not in {
            "starting",
            "scanning",
            "scanning posts",
            "scanning media photos",
            "scanning media videos",
            "scanning thread",
            "scanning history",
            "running",
            "waiting",
        }:
            self.finalized = True
        if self.path is None:
            return
        attempted = (
            f"{self.attempted} of {self.total_posts}"
            if self.total_posts is not None
            else str(self.attempted)
        )
        expected_total = self.expected if self.expected > 0 else self.saved
        match_label = "MATCH" if self.saved == expected_total else "MISMATCH"
        lines = [
            f"Status: {status}",
            f"Target: {self.url}",
            "",
            f"Media files saved: {self.saved}",
            f"Posts attempted: {attempted}",
            f"Completed posts skipped: {self.skipped}",
            f"Failures: {self.failures}",
            (
                f"Warnings: {self.warnings} | Errors: {self.failures} | "
                f"Mismatches: {self.mismatches}"
            ),
        ]
        if self.scope:
            lines.append(f"Profile scan: {self.scope}")
            lines.append(f"Unfinished selections attempted: {len(self.unfinished)}")
        if self.first_saved_post:
            lines.append(f"First post saved: {self.first_saved_post}")
            lines.append(f"Last post saved: {self.last_saved_post}")
        if detail:
            lines.append("")
            lines.append(detail)
        if self.results:
            lines.append("")
            lines.append("Results")
            lines.extend(self.results)
        elapsed = int(max(0.0, time.monotonic() - self.started_at))
        batch_suffix = ""
        if self.batch_size and self.saved_posts:
            batches = (self.saved_posts + self.batch_size - 1) // self.batch_size
            batch_suffix = (
                f" across {media_downloader.pluralize(batches, 'batch', 'batches')}"
            )
        lines.extend(
            [
                "",
                "Summary:",
                f"  Status: {status.lower()} (elapsed: {media_downloader.format_duration(elapsed)})",
                (
                    f"  Downloaded: {media_downloader.pluralize(self.saved_posts, 'post')}, "
                    f"{media_downloader.pluralize(self.saved, 'media file')} "
                    f"(expected {expected_total} — {match_label}){batch_suffix}"
                ),
                (
                    f"  Issues: {media_downloader.pluralize(self.warnings, 'warning')}, "
                    f"{media_downloader.pluralize(self.failures, 'error')}, "
                    f"{media_downloader.pluralize(self.mismatches, 'mismatch', 'mismatches')}"
                ),
            ]
        )
        if detail:
            lines.append(f"  Note: {detail}")
        text = "\n".join(lines) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(self.path)
        except OSError as err:
            logging.warning("Could not update the live summary: %s", err)
            self.path = None

    def record(self, result: str) -> None:
        if self.path is not None:
            self.results.append(result)
            self.update("Running")


@dataclass
class Checkpoint:
    path: Path
    # The old photo-only state uses one-based viewer indexes. The media state
    # uses zero-based attachment indexes from Media Downloader.
    posts: dict[str, list[str] | None]
    media: dict[str, list[int] | None] = field(default_factory=dict)
    completed_kinds: dict[str, list[str]] = field(default_factory=dict)
    expected: dict[str, int] = field(default_factory=dict)

    def is_complete(self, post_id: str, kind: str | None) -> bool:
        return (
            (post_id in self.media and self.media[post_id] is None)
            or (kind is not None and kind in self.completed_kinds.get(post_id, ()))
            or (
                kind == "photo"
                and post_id in self.posts
                and self.posts[post_id] is None
            )
        )

    def save(self) -> None:
        media_downloader.save_checkpoint(
            self.path,
            {
                "posts": self.posts,
                "media": self.media,
                "completed_kinds": self.completed_kinds,
                "expected": self.expected,
            },
        )


def checkpoint_path(handle: str, state_dir: Path | None = None) -> Path:
    folder = state_dir if state_dir is not None else media_downloader.DEFAULT_STATE_DIR
    return folder / f"x_posts_{handle.casefold()}.json"


def legacy_checkpoint_path(handle: str, state_dir: Path | None = None) -> Path:
    folder = state_dir if state_dir is not None else media_downloader.DEFAULT_STATE_DIR
    return folder / f"x_photos_{handle.casefold()}.json"


def history_checkpoint_path(state_dir: Path | None = None) -> Path:
    folder = state_dir if state_dir is not None else media_downloader.DEFAULT_STATE_DIR
    return folder / "x_history.json"


def search_query(url: str) -> str | None:
    """Return the decoded non-empty `q` parameter when url is an X search URL."""
    target = urlsplit(url.strip())
    if (
        target.scheme not in {"http", "https"}
        or target.netloc.lower() not in X_HOSTS
        or SEARCH_PATH.fullmatch(target.path) is None
    ):
        return None
    for key, value in parse_qsl(target.query, keep_blank_values=False):
        if key == "q" and value.strip():
            return value.strip()
    return None


def is_search_url(url: str) -> bool:
    """Return True when url is an X search URL with a non-empty query."""
    return search_query(url) is not None


def search_key(query: str) -> str:
    """Return a filesystem-safe, collision-resistant key for an X search query."""
    normalized = " ".join(query.strip().split()).casefold()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    slug = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")[:32]
    return f"{slug}_{digest}" if slug else digest


def search_checkpoint_path(query: str, state_dir: Path | None = None) -> Path:
    folder = state_dir if state_dir is not None else media_downloader.DEFAULT_STATE_DIR
    return folder / f"x_search_{search_key(query)}.json"


def is_history_url(url: str) -> bool:
    """Return True when url points to X's viewing history timeline (/i/history)."""
    target = urlsplit(url.strip())
    return (
        target.scheme in {"http", "https"}
        and target.netloc.lower() in X_HOSTS
        and HISTORY_PATH.fullmatch(target.path) is not None
    )


def profile_handle(url: str) -> str | None:
    """Return the X profile handle when url points to a user profile (not /search, /i, etc.)."""
    target = urlsplit(url.strip())
    if target.scheme not in {"http", "https"} or target.netloc.lower() not in X_HOSTS:
        return None
    match = PROFILE_PATH.fullmatch(target.path)
    if match and match[1].lower() not in NON_PROFILE_PATHS:
        return match[1]
    return None


def read_checkpoint(
    path: Path, *, legacy_paths: Sequence[Path] = ()
) -> Checkpoint | None:
    source = path
    if not source.exists():
        legacy = next((p for p in legacy_paths if p != path and p.exists()), None)
        if legacy is None:
            return None
        source = legacy
    try:
        stored = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as err:
        raise RuntimeError(f"Could not read checkpoint {source}.") from err
    posts = stored.get("posts") if isinstance(stored, dict) else None
    media = stored.get("media", {}) if isinstance(stored, dict) else None
    completed_kinds = (
        stored.get("completed_kinds", {}) if isinstance(stored, dict) else None
    )
    if not isinstance(posts, dict) or any(
        not post_id.isascii()
        or not post_id.isdigit()
        or (
            indexes is not None
            and (
                not isinstance(indexes, list)
                or any(
                    not isinstance(index, str) or not index.isdigit()
                    for index in indexes
                )
            )
        )
        for post_id, indexes in posts.items()
    ):
        raise RuntimeError(f"Invalid checkpoint data in {source}.")
    if not isinstance(media, dict) or any(
        not post_id.isascii()
        or not post_id.isdigit()
        or (
            indexes is not None
            and (
                not isinstance(indexes, list)
                or any(type(index) is not int or index < 0 for index in indexes)
            )
        )
        for post_id, indexes in media.items()
    ):
        raise RuntimeError(f"Invalid media checkpoint data in {source}.")
    if not isinstance(completed_kinds, dict) or any(
        not key.isascii()
        or not key.isdigit()
        or not isinstance(kinds, list)
        or any(kind not in ("photo", "video") for kind in kinds)
        for key, kinds in completed_kinds.items()
    ):
        raise RuntimeError(f"Invalid media types in {source}.")
    expected = stored.get("expected", {})
    if not isinstance(expected, dict) or any(
        not key.isascii() or not key.isdigit() or type(count) is not int or count < 1
        for key, count in expected.items()
    ):
        raise RuntimeError(f"Invalid expected media counts in {source}.")
    return Checkpoint(path, posts, media, completed_kinds, expected)


@contextmanager
def checkpoint_session(
    path: Path,
    label: str,
    *,
    fresh: bool = False,
    legacy_paths: Sequence[Path] = (),
) -> Iterator[Checkpoint]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            raise RuntimeError(f"A download is already running for {label}.") from err
        previous = None if fresh else read_checkpoint(path, legacy_paths=legacy_paths)
        checkpoint = previous or Checkpoint(path, {})
        existing_source = (
            path
            if path.exists()
            else next((p for p in legacy_paths if p != path and p.exists()), None)
        )
        if fresh and existing_source is not None:
            backup = path.with_name(
                f"{path.stem}.before-fresh-{time.time_ns()}{path.suffix}"
            )
            with existing_source.open("rb") as existing, backup.open("xb") as archived:
                shutil.copyfileobj(existing, archived)
            logging.info("Saved previous progress to %s", backup)
            checkpoint.save()
        yield checkpoint


@contextmanager
def profile_checkpoint(
    state_dir: Path, handle: str, *, fresh: bool = False
) -> Iterator[Checkpoint]:
    with checkpoint_session(
        checkpoint_path(handle, state_dir),
        f"@{handle}",
        fresh=fresh,
        legacy_paths=(legacy_checkpoint_path(handle, state_dir),),
    ) as checkpoint:
        yield checkpoint


@contextmanager
def history_checkpoint(state_dir: Path, *, fresh: bool = False) -> Iterator[Checkpoint]:
    with checkpoint_session(
        history_checkpoint_path(state_dir), "X history", fresh=fresh
    ) as checkpoint:
        yield checkpoint


@contextmanager
def search_checkpoint(
    state_dir: Path, query: str, *, fresh: bool = False
) -> Iterator[Checkpoint]:
    with checkpoint_session(
        search_checkpoint_path(query, state_dir), f"X search ({query})", fresh=fresh
    ) as checkpoint:
        yield checkpoint


def normalize_target(url: str) -> str:
    target = urlsplit(url.strip())
    if target.scheme not in {"http", "https"} or target.netloc.lower() not in X_HOSTS:
        raise ValueError(
            "Pass an https://x.com or https://twitter.com profile, search (/search?q=...), history (/i/history), post, photo, or video URL."
        )

    if HISTORY_PATH.fullmatch(target.path):
        return HISTORY_URL
    if SEARCH_PATH.fullmatch(target.path):
        pairs = parse_qsl(target.query, keep_blank_values=False)
        query_value = next(
            (value.strip() for key, value in pairs if key == "q" and value.strip()),
            None,
        )
        if not query_value:
            raise ValueError(
                "Pass an X search URL with a non-empty q=... query parameter."
            )
        updated: list[tuple[str, str]] = []
        saw_q = False
        saw_f = False
        for key, value in pairs:
            if key == "q":
                if not saw_q:
                    updated.append(("q", query_value))
                    saw_q = True
            elif key == "f":
                if not saw_f:
                    updated.append(("f", "media"))
                    saw_f = True
            else:
                updated.append((key, value))
        if not saw_f:
            updated.append(("f", "media"))
        return f"{ORIGIN}/search?{urlencode(updated)}"
    post = POST_PATH.fullmatch(target.path)
    if post:
        return ORIGIN + target.path.rstrip("/")
    profile = PROFILE_PATH.fullmatch(target.path)
    if profile and profile[1].lower() not in NON_PROFILE_PATHS:
        return f"{ORIGIN}/{profile[1]}"
    raise ValueError(
        "Pass an X profile, search (/search?q=...), history (/i/history), post, /photo/N, or /video/N URL."
    )


def requires_sign_in(page: Page) -> bool:
    return bool(LOGIN_URL.match(page.url)) or (
        page.get_by_role("dialog")
        .get_by_text(
            re.compile(r"don['’]t miss what['’]s happening|sign in to x", re.I)
        )
        .first.is_visible()
    )


def wait_for_sign_in(page: Page, timeout: int) -> None:
    logging.info("Sign in to X in the Chrome window. Waiting for you to finish…")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        page.wait_for_timeout(500)
        if urlsplit(page.url).hostname in X_HOSTS and not requires_sign_in(page):
            return
    raise SignInRequired(
        "Sign-in is still required. Finish in Chrome and rerun the same command."
    )


def open_target(page: Page, url: str, timeout: float, login_timeout: int = 0) -> None:
    page.bring_to_front()
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
    if response and response.status >= 400:
        raise RuntimeError(f"X returned HTTP {response.status} for {url}.")
    if login_timeout:
        # X can redirect to sign-in after the first document has loaded.
        page.wait_for_timeout(1200)
        if requires_sign_in(page):
            wait_for_sign_in(page, login_timeout)
            open_target(page, url, timeout)


def scroll_batches(
    page: Page,
    read_items: Callable[[], list[ScrollItem]],
    pause_requested: Callable[[], bool],
) -> Iterator[list[ScrollItem]]:
    stalls = 0
    while stalls < 4 and not pause_requested():
        page.bring_to_front()
        items = read_items()
        yield items

        if pause_requested():
            return
        before = page.evaluate("window.scrollY")
        page.evaluate("window.scrollBy(0, Math.floor(window.innerHeight * 0.8))")
        for _ in range(SCROLL_WAIT_SECONDS):
            page.wait_for_timeout(1000)
            if pause_requested():
                return
            if page.evaluate("window.scrollY") != before or read_items() != items:
                stalls = 0
                break
        else:
            stalls += 1


def timeline_posts(
    page: Page,
    handle: str | None,
    timeout: float,
    pause_requested: Callable[[], bool],
    *,
    include_reposts: bool = False,
    kind: str | None = None,
) -> Iterator[PostTarget]:
    articles = page.locator(TIMELINE_POST)
    empty = page.get_by_text(
        re.compile(
            r"hasn[’']t (?:posted|shared)|no (?:posts|media|videos|photos|history) yet|haven[’']t viewed",
            re.I,
        )
    )
    articles.or_(empty).first.wait_for(state="visible", timeout=timeout * 1000)

    def read_articles() -> list[
        tuple[str | None, list[str], str | None, str | None, list[str]]
    ]:
        return articles.evaluate_all(TIMELINE_MEDIA, MEDIA_LINK)

    expected_handle = handle.casefold() if handle is not None else None
    seen: set[str] = set()
    for batch in scroll_batches(page, read_articles, pause_requested):
        for post_id, links, reposter, primary, kinds in batch:
            if not primary or not post_id or post_id in seen:
                continue
            if kind is not None and kind not in kinds:
                continue
            address = urlsplit(primary)
            post = POST_PATH.fullmatch(address.path)
            if address.hostname not in X_HOSTS or not post or post[2] != post_id:
                continue
            if expected_handle is not None:
                if reposter is not None:
                    if not include_reposts:
                        continue
                    if reposter:
                        repost_url = urlsplit(reposter)
                        if (
                            repost_url.hostname not in X_HOSTS
                            or repost_url.path.rstrip("/").casefold()
                            != f"/{expected_handle}"
                        ):
                            continue
                elif post[1].casefold() != expected_handle:
                    continue

            post_url = f"{ORIGIN}/{post[1]}/status/{post_id}"
            attachments = dict.fromkeys(
                ORIGIN + urlsplit(link).path.rstrip("/")
                for link in links
                if urlsplit(link).hostname in X_HOSTS
                and urlsplit(link)
                .path.casefold()
                .startswith(post_url.casefold().removeprefix(ORIGIN) + "/")
            )
            seen.add(post_id)
            yield PostTarget(
                post_url, tuple(attachments), kind=kind, kinds=tuple(kinds)
            )


READ_GRID_TILES_JS = """links => {
    const items = links.map((link, index) => {
        const rect = link.getBoundingClientRect();
        return {
            href: link.href,
            top: rect.top + window.scrollY,
            left: rect.left + window.scrollX,
            height: rect.height || 0,
            index,
        };
    });
    const byTop = [...items].sort(
        (a, b) => a.top - b.top || a.left - b.left || a.index - b.index
    );
    const rows = [];
    for (const item of byTop) {
        if (!rows.length) {
            rows.push([item]);
            continue;
        }
        const current = rows[rows.length - 1];
        const refTop = current[0].top;
        const tolerance = Math.max(20, (current[0].height || item.height || 100) * 0.4);
        if (Math.abs(item.top - refTop) <= tolerance) {
            current.push(item);
        } else {
            rows.push([item]);
        }
    }
    const ordered = [];
    for (const row of rows) {
        row.sort((a, b) => a.left - b.left || a.top - b.top || a.index - b.index);
        for (const item of row) ordered.push(item.href);
    }
    return ordered;
}"""


def photo_grid_posts(
    page: Page, handle: str, timeout: float, pause_requested: Callable[[], bool]
) -> Iterator[PostTarget]:
    tiles = page.locator(f"a:has(> {TILE_BUTTON})")
    empty = page.get_by_text(
        re.compile(r"hasn[’']t (?:posted|shared)|no (?:media|photos) yet", re.I)
    )
    tiles.or_(empty).first.wait_for(state="visible", timeout=timeout * 1000)

    def read_tiles() -> list[str]:
        return tiles.evaluate_all(READ_GRID_TILES_JS)

    seen: set[str] = set()
    for batch in scroll_batches(page, read_tiles, pause_requested):
        for link in batch:
            address = urlsplit(link)
            post = POST_PATH.fullmatch(address.path)
            if (
                address.hostname not in X_HOSTS
                or not post
                or post[1].casefold() != handle.casefold()
                or post[3] != "photo"
                or post[2] in seen
            ):
                continue
            seen.add(post[2])
            tile = ORIGIN + address.path.rstrip("/")
            yield PostTarget(
                f"{ORIGIN}/{post[1]}/status/{post[2]}",
                (tile,),
                kind="photo",
                tile=tile,
            )


@dataclass(frozen=True)
class DownloadResult:
    saved: int
    total: int
    text: str


CLICK_READY_PROBE_JS = """button => {
    const parent = button.parentElement;
    if (!parent || !button.isConnected) return false;
    const probe = document.createElement('span');
    probe.style.display = 'none';
    parent.append(probe);
    let reached = false;
    probe.addEventListener('click', event => {
        reached = true;
        event.preventDefault();
        event.stopPropagation();
    });
    try {
        probe.click();
    } finally {
        probe.remove();
    }
    return reached;
}"""

CLICK_BUTTON_JS = """button => {
    if (!button.isConnected) return false;
    let reached = false;
    const onClick = () => { reached = true; };
    button.addEventListener('click', onClick, { once: true });
    try {
        button.click();
    } finally {
        button.removeEventListener('click', onClick);
    }
    return reached;
}"""


def _wait_and_click_download_button(
    page: Page, button: Locator, before_seq: int, timeout: float
) -> None:
    """Wait until X's React hydration capture gate stops swallowing clicks, then click."""
    from playwright.sync_api import Error as PlaywrightError

    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                "X blocked clicks on the Media Downloader button before the timeout."
            )
        try:
            button.wait_for(state="visible", timeout=remaining * 1000)
            # X's React selective hydration registers a document-level capture click
            # listener that calls stopPropagation() on clicks inside dehydrated
            # Suspense boundaries. Probe a harmless sibling element first so we
            # never drop or duplicate the extension button click.
            if button.evaluate(CLICK_READY_PROBE_JS, timeout=remaining * 1000):
                # The X viewer backdrop can intercept pointer input to the extension button.
                if button.evaluate(CLICK_BUTTON_JS, timeout=remaining * 1000):
                    return
                if media_downloader.read_toast(page).seq > before_seq:
                    return
        except PlaywrightError:
            if page.is_closed():
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                "X blocked clicks on the Media Downloader button before the timeout."
            )
        page.wait_for_timeout(min(150, remaining * 1000))


def click_download(page: Page, button: Locator, timeout: float) -> DownloadResult:
    button.wait_for(state="visible", timeout=timeout * 1000)
    media_downloader.install_toast_observer(page)
    before = media_downloader.read_toast(page).seq
    _wait_and_click_download_button(page, button, before, timeout)
    toast, expected = media_downloader.wait_for_download_toast(page, before, timeout)
    if toast is None:
        raise UnconfirmedDownload(
            "Media Downloader did not confirm the batch before the timeout. Check Chrome's downloads before resuming."
        )
    saved, total = media_downloader.parse_toast_counts(toast.text, toast.kind, expected)
    return DownloadResult(saved, total, toast.text)


def post_article(
    page: Page, post_id: str, *, in_timeline: bool = False
) -> Locator | None:
    articles = page.locator(TIMELINE_POST)
    main = articles.and_(page.locator(MAIN_POST))
    linked = articles.filter(
        has=page.locator(
            f'a[href$="/status/{post_id}"], a[href*="/status/{post_id}/photo/"], '
            f'a[href*="/status/{post_id}/video/"], a[href$="/status/{post_id}/analytics"], '
            f'a[href*="in_reply_to={post_id}&"], a[href$="in_reply_to={post_id}"]'
        )
    )
    if not in_timeline and main.first.is_visible():
        return main.first
    # A quoting post can also link to the requested ID. Use the article's own ID.
    for index, row in enumerate(linked.evaluate_all(TIMELINE_MEDIA, MEDIA_LINK)):
        if row[0] == post_id:
            return linked.nth(index)
    # On a permalink the main article can still be rendering.
    return None if in_timeline else main.first


def tile_link(page: Page, tile: str) -> Locator:
    path = urlsplit(tile).path
    return (
        page.locator(f'a[href$="{path}"], a[href*="{path}?"], a[href$="{path}/"]')
        .filter(has=page.locator(TILE_BUTTON))
        .first
    )


def scan_button(page: Page, target: PostTarget, post_id: str) -> Locator | None:
    if target.tile:
        return tile_link(page, target.tile).locator(TILE_BUTTON)
    article = post_article(page, post_id, in_timeline=True)
    return article.locator(POST_BUTTON).first if article is not None else None


def format_target_label(url: str) -> str:
    """Return '@handle (url)', 'X search ...', 'X history (url)', or 'url'."""
    if not url:
        return "X target"
    if HISTORY_PATH.fullmatch(urlsplit(url).path):
        return f"X history ({url})"
    if (query := search_query(url)) is not None:
        return f"X search '{query}' ({url})"
    if (handle := profile_handle(url)) is not None:
        return f"@{handle} ({url})"
    return url


def format_run_notification(status: str, url: str, progress: RunProgress) -> str:
    """Format a run-level Discord notification matching the IG scripts' standard."""
    target_label = format_target_label(url or progress.url)
    elapsed_str = media_downloader.format_duration(
        int(max(0.0, time.monotonic() - progress.started_at))
    )
    batch_part = ""
    if progress.batch_size and progress.saved_posts:
        batches = (
            progress.saved_posts + progress.batch_size - 1
        ) // progress.batch_size
        batch_part = (
            f" across {media_downloader.pluralize(batches, 'batch', 'batches')}"
        )
    if status == "paused":
        msg = (
            f"⏸️ Paused X media download for {target_label} — "
            f"{progress.saved_posts} post(s), {progress.saved} media downloaded so far"
            f"{batch_part} in {elapsed_str}."
        )
        if progress.skipped:
            msg += f" Skipped: {progress.skipped}."
        if progress.failures:
            msg += f" Errors: {progress.failures}."
        msg += " Re-run with the same URL to resume."
        return msg

    expected_total = progress.expected if progress.expected > 0 else progress.saved
    if progress.failures > 0:
        msg = (
            f"⚠️ X media download finished with unfinished downloads for {target_label} — "
            f"{progress.saved_posts} post(s), {progress.saved} media downloaded "
            f"(expected {expected_total}){batch_part} in {elapsed_str}."
        )
    else:
        msg = (
            f"✅ All X media downloaded for {target_label} — "
            f"{progress.saved_posts} post(s), {progress.saved} media downloaded"
            f"{batch_part} in {elapsed_str}."
        )
    if progress.skipped:
        msg += f" Skipped: {progress.skipped}."
    if progress.warnings:
        msg += f" Warnings: {progress.warnings}."
    if progress.failures:
        msg += f" Errors: {progress.failures}."
    if progress.mismatches:
        msg += f" Mismatches: {progress.mismatches}."
    return msg


def notify_discord(args: argparse.Namespace, message: str) -> bool:
    """Post a Discord notification when a webhook is configured."""
    if getattr(args, "setup_only", False):
        return False
    webhook_url = (getattr(args, "webhook_url", None) or "").strip()
    if not webhook_url:
        return False
    try:
        return media_downloader.send_discord(
            webhook_url, message, user_agent="twitter-posts-auto/1.0"
        )
    except ValueError:
        logging.warning("Discord webhook URL is invalid.")
        return False


def wait_for_download_delay(
    seconds: int,
    reason: str,
    progress: RunProgress,
    pause_requested: Callable[[], bool],
) -> bool:
    """Report a pacing delay and return whether it was paused."""
    if seconds:
        duration = media_downloader.format_duration(seconds)
        message = f"Waiting {duration} {reason}."
        logging.info("%s", message)
        progress.update("Waiting", message)
    return media_downloader.sleep_interruptible(seconds, stop_check=pause_requested)


@dataclass(frozen=True)
class Attachment:
    index: int
    kind: str
    url: str


def visible_attachments(
    post: str, links: tuple[str, ...], kinds: tuple[str, ...]
) -> list[Attachment]:
    found: dict[int, Attachment] = {}
    ambiguous: set[int] = set()
    for link in links:
        address = urlsplit(link)
        path = address.path.rstrip("/")
        match = POST_PATH.fullmatch(path)
        if (
            address.hostname not in X_HOSTS
            or not match
            or not match[3]
            or not match[4]
            or (ORIGIN + path.rsplit("/", 2)[0]).casefold() != post.casefold()
        ):
            continue
        item = Attachment(int(match[4]) - 1, match[3], ORIGIN + path)
        if item.index in found and found[item.index].kind != item.kind:
            ambiguous.add(item.index)
        found[item.index] = item
    if not found and kinds == ("video",):
        found[0] = Attachment(0, "video", f"{post}/video/1")
    return [item for index, item in sorted(found.items()) if index not in ambiguous]


def resolved_attachments(
    button: Locator, post: str, timeout: float
) -> list[Attachment] | None:
    # The stock extension already exposes native media on X's React layout.
    # On the other layout, the worker can use the post's own attachment links.
    kinds = button.evaluate(
        """(button, id) => {
            const target = button.parentElement || button;
            target.removeAttribute('data-md-media');
            target.setAttribute('data-md-want', id);
            try {
                target.dispatchEvent(new CustomEvent('md:resolve', { bubbles: true }));
                const post = JSON.parse(target.getAttribute('data-md-media') || 'null');
                if (post?.id !== id || !Array.isArray(post.media)) return null;
                return post.media.map(item =>
                    item.type === 'video' || item.type === 'animated_gif' ? 'video' : 'photo'
                );
            } finally {
                target.removeAttribute('data-md-want');
                target.removeAttribute('data-md-media');
            }
        }""",
        post.rsplit("/", 1)[1],
        timeout=timeout * 1000,
    )
    if kinds is None:
        return None
    return [
        Attachment(index, kind, f"{post}/{kind}/{index + 1}")
        for index, kind in enumerate(kinds)
    ]


def download_post(
    page: Page,
    target: PostTarget,
    args: argparse.Namespace,
    progress: RunProgress,
    checkpoint: Checkpoint | None,
    before_click: Callable[[], bool],
    *,
    attachment: tuple[str, int] | None,
    detail_tab: Callable[[], Page] | None = None,
) -> None:
    from playwright.sync_api import Error as PlaywrightError

    post = target.url
    post_id = post.rsplit("/", 1)[1]
    confirmed = set(checkpoint.media.get(post_id) or ()) if checkpoint else set()
    legacy = checkpoint.posts.get(post_id, []) if checkpoint else []
    old_photos = None if legacy is None else {int(index) - 1 for index in legacy}
    kind, only = attachment if attachment else (target.kind, None)
    on_scan_page = detail_tab is not None

    def is_saved(item: Attachment) -> bool:
        return item.index in confirmed or (
            item.kind == "photo" and (old_photos is None or item.index in old_photos)
        )

    def attempt(
        button: Locator,
        *,
        item_url: str | None = None,
        notify_failure: bool = True,
    ) -> DownloadResult | None:
        if before_click():
            return None
        target_url = item_url or post
        if on_scan_page and target.tile:
            link = tile_link(page, target.tile)
            try:
                page.bring_to_front()
                link.scroll_into_view_if_needed(timeout=5000)
                link.hover(timeout=5000)
            except PlaywrightError:
                logging.debug(
                    "Could not hover tile %s before download click",
                    target.tile,
                    exc_info=True,
                )
        try:
            result = click_download(page, button, args.timeout)
        except PlaywrightError as err:
            result = DownloadResult(0, 0, str(err).partition("\n")[0])
        toast_kind = media_downloader.classify_toast(result.text).kind
        progress.expected += result.total
        if result.saved:
            progress.saved += result.saved
            if post_id not in progress.saved_post_ids:
                progress.saved_post_ids.add(post_id)
                progress.saved_posts += 1
            progress.first_saved_post = progress.first_saved_post or post
            progress.last_saved_post = post
        mismatch = result.saved != result.total
        if mismatch:
            progress.mismatches += 1
        if toast_kind == "warning":
            progress.warnings += 1
        if toast_kind == "error" or not result.total or mismatch:
            logging.warning("Download issue on %s: %s", target_url, result.text)
        elif toast_kind == "warning":
            logging.warning("Download warning on %s: %s", target_url, result.text)
            notify_discord(
                args, f"⚠️ Downloaded with warning on {target_url}: {result.text}"
            )
        else:
            logging.info("Saved %s (%s)", target_url, result.text)
        if notify_failure:
            if toast_kind == "error" or result.saved <= 0:
                notify_discord(
                    args, f"❌ Download failed on {target_url}: {result.text}"
                )
            elif mismatch:
                notify_discord(
                    args,
                    f"⚠️ Media count mismatch on {target_url}: "
                    f"downloaded {result.saved} of {result.total} expected ({result.text})",
                )
        if progress.batch_size and progress.attempted:
            batch_num = (progress.attempted - 1) // progress.batch_size + 1
            slot_num = (progress.attempted - 1) % progress.batch_size + 1
            prefix = f"- Batch {batch_num}, Post {slot_num}: "
        else:
            prefix = "- "
        flag = " [MISMATCH]" if mismatch else ""
        status_tag = (
            " [error]"
            if toast_kind == "error" or (result.total == 0 and result.saved == 0)
            else " [warning]"
            if toast_kind == "warning"
            else ""
        )
        detail_note = f" — {result.text}" if status_tag or flag else ""
        progress.record(
            f"{prefix}{target_url}{status_tag} media: {result.saved}/{result.total}{flag}{detail_note}"
        )
        return result

    expected = checkpoint.expected.get(post_id, 0) if checkpoint else 0

    def remember_size(size: int) -> None:
        nonlocal expected
        if size > expected:
            expected = size
            if checkpoint:
                checkpoint.expected[post_id] = size
                checkpoint.save()

    def mark_complete(completed: set[str]) -> None:
        if checkpoint is None or not completed:
            return
        completed.update(checkpoint.completed_kinds.get(post_id, ()))
        if completed == {"photo", "video"}:
            checkpoint.media[post_id] = None
            checkpoint.expected.pop(post_id, None)
            checkpoint.completed_kinds.pop(post_id, None)
        else:
            checkpoint.completed_kinds[post_id] = sorted(completed)
        checkpoint.save()

    def use_detail_tab() -> None:
        nonlocal page, on_scan_page
        if detail_tab is not None:
            page = detail_tab()
        on_scan_page = False

    discovered = visible_attachments(post, target.attachments, target.kinds)
    known_attachments = {(item.index, item.kind) for item in discovered}
    if attachment is not None:
        known_attachments.add((attachment[1], attachment[0]))

    def open_post() -> tuple[
        Locator, list[Attachment], list[Attachment] | None, tuple[str, ...]
    ]:
        use_detail_tab()
        open_target(page, post, args.timeout, args.login_timeout)

        def is_target(url: str) -> bool:
            address = urlsplit(url)
            match = POST_PATH.fullmatch(address.path)
            return (
                address.hostname in X_HOSTS
                and match is not None
                and match[2] == post_id
                and match[3] is None
            )

        page.wait_for_url(is_target, timeout=args.timeout * 1000)
        deadline = time.monotonic() + args.timeout
        while True:
            article = post_article(page, post_id)
            if article is not None:
                button = article.locator(POST_BUTTON).first
                if button.is_visible():
                    exact = resolved_attachments(button, post, args.timeout)
                    items = exact
                    if items is None:
                        rows = article.evaluate_all(TIMELINE_MEDIA, MEDIA_LINK)
                        row = next((row for row in rows if row[0] == post_id), None)
                        kinds = tuple(row[4]) if row else ()
                        items = (
                            visible_attachments(post, tuple(row[1]), kinds)
                            if row
                            else []
                        )
                    else:
                        kinds = tuple(dict.fromkeys(item.kind for item in items))
                    available = {(item.index, item.kind) for item in items}
                    if (
                        items
                        and len(items) >= expected
                        and known_attachments <= available
                    ):
                        return button, items, exact, kinds
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"Post or its known attachments did not load in time at {post}."
                )
            page.wait_for_timeout(min(250, remaining * 1000))

    def has_complete_catalog(
        catalog: list[Attachment],
        catalog_exact: list[Attachment] | None,
        catalog_kinds: tuple[str, ...],
        *,
        from_permalink: bool,
    ) -> bool:
        if catalog_exact is not None:
            return bool(catalog_exact) and len(catalog_exact) >= expected
        return (
            from_permalink
            and bool(catalog)
            and len(catalog) >= expected
            and {item.kind for item in catalog} == set(catalog_kinds)
            and [item.index for item in catalog] == list(range(len(catalog)))
        )

    progress.update("Running", f"Downloading attachments from {post}")
    button = scan_button(page, target, post_id) if on_scan_page else None
    if button is None or not button.is_visible():
        button, items, exact, kinds = open_post()
    else:
        items = discovered
        kinds = target.kinds
        exact = resolved_attachments(button, post, args.timeout)
        if exact is None and (not items or kind is not None or args.limit is not None):
            button, items, exact, kinds = open_post()
    if exact is not None:
        items = exact
        kinds = tuple(dict.fromkeys(item.kind for item in exact))
    remember_size(len(items))
    complete_catalog = has_complete_catalog(
        items, exact, kinds, from_permalink=not on_scan_page
    )
    remaining = None if args.limit is None else args.limit - progress.saved
    all_types_selected = kind is None or (
        complete_catalog and all(item.kind == kind for item in items)
    )
    fits = remaining is None or (complete_catalog and len(items) <= remaining)
    if (
        items
        and only is None
        and all_types_selected
        and fits
        and (
            not any(map(is_saved, items))
            or (exact is None and kind is None and remaining is None)
        )
    ):
        result = attempt(button, notify_failure=False)
        if result is None:
            return
        remember_size(result.total)
        if (
            result.total > 0
            and result.total >= expected
            and result.saved == result.total
            and (exact is None or len(exact) == result.total)
        ):
            mark_complete({"photo", "video"})
            return
        if on_scan_page:
            button, items, exact, kinds = open_post()
            remember_size(len(items))
            complete_catalog = has_complete_catalog(
                items, exact, kinds, from_permalink=True
            )
            all_types_selected = kind is None or (
                complete_catalog and all(item.kind == kind for item in items)
            )
            fits = remaining is None or (complete_catalog and len(items) <= remaining)
            if result.saved == 0 and all_types_selected and fits and items:
                result = attempt(button, notify_failure=False)
                if result is None:
                    return
                remember_size(result.total)
                if (
                    result.total > 0
                    and result.total >= expected
                    and result.saved == result.total
                    and (exact is None or len(exact) == result.total)
                ):
                    mark_complete({"photo", "video"})
                    return
        if result.total >= expected and result.total > 0:
            complete_catalog = [item.index for item in items] == list(
                range(result.total)
            )
        if expected > len(items):
            complete_catalog = False
            msg = f"Found only {len(items)} of {expected} attachment links for {post}."
            logging.error("%s", msg)
            notify_discord(args, f"⚠️ {msg}")

    selected = [
        item
        for item in items
        if (kind is None or item.kind == kind) and (only is None or item.index == only)
    ]
    if not selected and (only is not None or not complete_catalog):
        progress.failures += 1
        message = f"Could not find the requested native attachments for {post}."
        logging.error("%s", message)
        progress.record(message)
        notify_discord(args, f"❌ {message}")
        return

    total_selected = len(selected)
    total_items = max(len(items), expected)
    for position, item in enumerate(selected, 1):
        if is_saved(item):
            continue
        if args.limit is not None and progress.saved >= args.limit:
            break
        if only is not None:
            opening = f"Opening {item.kind} attachment {item.index + 1} of {total_items} in {post}"
        elif total_selected != total_items or item.index + 1 != position:
            opening = (
                f"Opening {item.kind} {position} of {total_selected} "
                f"(attachment {item.index + 1} of {total_items}) in {post}"
            )
        else:
            opening = f"Opening {item.kind} attachment {position} of {total_selected} in {post}"
        logging.info("%s", opening)
        progress.update("Running", opening)
        try:
            use_detail_tab()
            open_target(page, item.url, args.timeout, args.login_timeout)
            page.wait_for_url(
                lambda url: (
                    urlsplit(url).netloc.lower() in X_HOSTS
                    and urlsplit(url).path.rstrip("/").casefold()
                    == urlsplit(item.url).path.casefold()
                ),
                timeout=args.timeout * 1000,
            )
            result = attempt(
                page.locator(VIEWER_BUTTON).first,
                item_url=item.url,
                notify_failure=True,
            )
        except PlaywrightError as err:
            progress.failures += 1
            err_line = str(err).partition("\n")[0]
            message = f"Could not open {item.url}: {err_line}"
            logging.error("%s", message)
            progress.record(message)
            notify_discord(args, f"❌ Download failed on {item.url}: {err_line}")
            continue
        if result is None:
            break
        if (result.saved, result.total) != (1, 1):
            progress.failures += 1
            continue
        confirmed.add(item.index)
        if checkpoint:
            checkpoint.media[post_id] = sorted(confirmed)
            checkpoint.save()

    if complete_catalog:
        mark_complete(
            {
                media_kind
                for media_kind in ("photo", "video")
                if all(is_saved(item) for item in items if item.kind == media_kind)
            }
        )
    elif only is None and (args.limit is None or progress.saved < args.limit):
        progress.failures += 1
        message = f"{post}: attachment count unconfirmed. Kept for retry."
        progress.record(message)
        notify_discord(
            args, f"⚠️ Attachment count unconfirmed on {post}. Kept for retry."
        )


def download_posts(
    page: Page,
    posts: Iterator[PostTarget],
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    *,
    checkpoint: Checkpoint | None = None,
    attachment: tuple[str, int] | None = None,
    progress: RunProgress | None = None,
    detail_tab: Callable[[], Page] | None = None,
) -> int:
    from playwright.sync_api import Error as PlaywrightError

    progress = progress if progress is not None else RunProgress("")
    pacing: DownloadPacing = args.pacing
    progress.batch_size = pacing.batch_size
    progress.update("Scanning", "Looking for unfinished posts.")
    delay_due = False
    attempted_posts: set[str] = set()

    def before_click() -> bool:
        nonlocal delay_due
        if pause_requested():
            return True
        if delay_due:
            seconds = media_downloader.choose_item_delay_seconds(
                pacing.item_delay_min, pacing.item_delay_max
            )
            if wait_for_download_delay(
                seconds, "before the next download", progress, pause_requested
            ):
                return True
        delay_due = True
        return False

    for target in posts:
        if pause_requested():
            break
        post = target.url
        post_id = post.rsplit("/", 1)[1]
        if checkpoint and checkpoint.is_complete(post_id, target.kind):
            progress.skipped += 1
            progress.update("Scanning", "Looking for unfinished posts.")
            continue
        new_post = post_id not in attempted_posts
        if (
            new_post
            and progress.attempted
            and progress.attempted % pacing.batch_size == 0
        ):
            minutes = media_downloader.choose_row_delay_minutes(
                pacing.delay_min, pacing.delay_max
            )
            if minutes:
                if wait_for_download_delay(
                    minutes * 60,
                    "before the next post batch",
                    progress,
                    pause_requested,
                ):
                    break
                delay_due = False
        if new_post:
            attempted_posts.add(post_id)
            progress.attempted += 1
        post_label = (
            f"Post {progress.attempted} of {progress.total_posts}"
            if progress.total_posts is not None
            else f"Post {progress.attempted}"
        )
        logging.info("%s: %s", post_label, post)
        if checkpoint:
            progress.unfinished.add((post_id, target.kind))
            if post_id not in checkpoint.media:
                checkpoint.media[post_id] = []
                checkpoint.save()
        progress.update("Running", f"Downloading {post}")
        try:
            download_post(
                page,
                target,
                args,
                progress,
                checkpoint,
                before_click,
                attachment=attachment,
                detail_tab=detail_tab,
            )
        except (SignInRequired, UnconfirmedDownload):
            raise
        except (RuntimeError, PlaywrightError) as err:
            progress.failures += 1
            message = f"Could not download {post}: {err}".partition("\n")[0]
            logging.error("%s", message)
            progress.record(message)
            notify_discord(args, f"❌ {message}")
        if checkpoint:
            for kind in (None, "photo", "video"):
                if checkpoint.is_complete(post_id, kind):
                    progress.unfinished.discard((post_id, kind))
        if (
            progress.attempted == args.max_posts
            or (args.limit is not None and progress.saved >= args.limit)
            or pause_requested()
        ):
            break

    if pause_requested():
        logging.info("Paused. Run the same profile URL again to continue.")
        status = "paused"
    elif progress.failures:
        status = "finished with errors"
    else:
        status = "finished"
    summary = progress.counts()
    progress.update(status.capitalize(), summary)
    logging.info("%s", summary)
    notify_discord(
        args,
        format_run_notification(
            status, getattr(args, "url", "") or progress.url, progress
        ),
    )
    return int(progress.failures > 0)


def profile_posts(
    page: Page,
    handle: str,
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress,
) -> Iterator[PostTarget]:
    kind = MEDIA_TYPES[args.media_type]
    if args.scan_source == "posts":
        logging.info("Scanning Posts.")
        progress.update("Scanning Posts")
        open_target(page, args.url, args.timeout, args.login_timeout)
        page.evaluate("window.scrollTo(0, 0)")
        yield from timeline_posts(
            page,
            handle,
            args.timeout,
            pause_requested,
            include_reposts=args.include_reposts,
            kind=kind,
        )
        return

    if kind != "video" and not pause_requested():
        logging.info("Scanning Media Photos.")
        progress.update("Scanning Media Photos")
        open_target(
            page, f"{args.url}/media?filter=photo", args.timeout, args.login_timeout
        )
        page.evaluate("window.scrollTo(0, 0)")
        yield from photo_grid_posts(page, handle, args.timeout, pause_requested)
    if kind != "photo" and not pause_requested():
        logging.info("Scanning Media Videos.")
        progress.update("Scanning Media Videos")
        open_target(page, f"{args.url}/media", args.timeout, args.login_timeout)
        page.evaluate("window.scrollTo(0, 0)")
        yield from timeline_posts(
            page, handle, args.timeout, pause_requested, kind="video"
        )


def read_conversation_cells(page: Page) -> list[ThreadCell]:
    """Read conversation cells (posts, separators, and stop markers) in DOM order."""
    raw_items = page.evaluate(CONVERSATION_CELLS, MEDIA_LINK)
    cells: list[ThreadCell] = []
    for item in raw_items or ():
        kind = str(item.get("kind", ""))
        if kind != "post":
            cells.append(ThreadCell(kind=kind))
            continue
        cells.append(
            ThreadCell(
                kind="post",
                post_id=item.get("id") or None,
                author=item.get("author") or None,
                is_main=bool(item.get("isMain")),
                media=tuple(item.get("media") or ()),
                kinds=tuple(item.get("kinds") or ()),
                connects_below=bool(item.get("connectsBelow")),
                connects_above=bool(item.get("connectsAbove")),
            )
        )
    return cells


def find_focal_index(cells: list[ThreadCell], focal_id: str) -> int | None:
    """Return the index of the focal status post inside conversation cells."""
    for idx, cell in enumerate(cells):
        if cell.kind == "post" and cell.post_id == focal_id:
            return idx
    for idx, cell in enumerate(cells):
        if cell.kind == "post" and cell.is_main:
            return idx
    return None


def topmost_same_author_ancestor(
    cells: list[ThreadCell], focal_id: str, author: str
) -> ThreadCell | None:
    """Return the topmost contiguous same-author ancestor above the focal post."""
    focal_idx = find_focal_index(cells, focal_id)
    if focal_idx is None:
        return None
    expected = author.casefold()
    topmost: ThreadCell | None = None
    for idx in range(focal_idx - 1, -1, -1):
        cell = cells[idx]
        if cell.kind == "stop":
            break
        if cell.kind != "post":
            continue
        if not cell.author or cell.author.casefold() != expected:
            break
        if cell.post_id and cell.post_id != focal_id:
            topmost = cell
    return topmost


def direct_same_author_reply_clusters(
    cells: list[ThreadCell], focal_id: str, author: str
) -> tuple[list[list[ThreadCell]], bool]:
    """Group replies below the focal post into clusters and return same-author direct clusters.

    Returns (same_author_clusters, reached_stop_section).
    Replies by the author inside another user's reply cluster are ignored because
    they reply to that user rather than directly continuing the focal post.
    """
    focal_idx = find_focal_index(cells, focal_id)
    if focal_idx is None:
        return [], False
    expected = author.casefold()
    clusters: list[list[ThreadCell]] = []
    current: list[ThreadCell] | None = None
    reached_stop = False
    for cell in cells[focal_idx + 1 :]:
        if cell.kind == "stop":
            reached_stop = True
            break
        if cell.kind != "post":
            current = None
            continue
        if current is not None and (current[-1].connects_below or cell.connects_above):
            current.append(cell)
        else:
            current = [cell]
            clusters.append(current)

    author_clusters: list[list[ThreadCell]] = []
    seen_heads: set[str] = set()
    for cluster in clusters:
        head = cluster[0]
        if (
            head.post_id
            and head.post_id != focal_id
            and head.author
            and head.author.casefold() == expected
            and head.post_id not in seen_heads
        ):
            seen_heads.add(head.post_id)
            author_clusters.append(cluster)
    return author_clusters, reached_stop


def target_from_thread_cell(
    cell: ThreadCell, author: str, *, kind_filter: str | None = None
) -> PostTarget | None:
    """Convert a conversation post cell into a PostTarget if it has matching media."""
    if not cell.post_id:
        return None
    post_author = cell.author or author
    post_url = f"{ORIGIN}/{post_author}/status/{cell.post_id}"
    attachments = dict.fromkeys(
        ORIGIN + urlsplit(link).path.rstrip("/")
        for link in cell.media
        if urlsplit(link).hostname in X_HOSTS
        and urlsplit(link)
        .path.casefold()
        .startswith(post_url.casefold().removeprefix(ORIGIN) + "/")
    )
    if not attachments and not cell.kinds:
        return None
    if kind_filter is not None and kind_filter not in cell.kinds:
        return None
    return PostTarget(
        post_url,
        tuple(attachments),
        kind=kind_filter,
        kinds=cell.kinds,
    )


def discover_self_thread(
    page: Page,
    start_url: str,
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress,
    *,
    set_total: bool = True,
) -> list[PostTarget]:
    """Walk up to the topmost same-author post, then collect linear self-thread replies.

    Skips text-only same-author replies while continuing down the chain, and stops
    if the author has multiple separate direct reply branches under a post.
    """
    match = POST_PATH.fullmatch(urlsplit(start_url).path)
    if match is None or match[3] is not None:
        raise ValueError(
            "--thread requires an X post URL without /photo/N or /video/N."
        )
    author = match[1]
    start_id = match[2]
    kind_filter = MEDIA_TYPES[args.media_type]

    def open_and_read(post_id: str) -> list[ThreadCell]:
        url = f"{ORIGIN}/{author}/status/{post_id}"
        open_target(page, url, args.timeout, args.login_timeout)
        deadline = time.monotonic() + args.timeout
        while True:
            cells = read_conversation_cells(page)
            if find_focal_index(cells, post_id) is not None:
                # Give replies a brief moment to settle beneath the focal post.
                page.wait_for_timeout(500)
                return read_conversation_cells(page)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"Post did not load in time at {url}.")
            page.wait_for_timeout(min(250, remaining * 1000))

    # Phase 1: Walk upward to the topmost contiguous same-author post.
    current_id = start_id
    visited_up: set[str] = set()
    progress.update("Scanning Thread", f"Finding top post of @{author}'s thread...")
    cells = open_and_read(current_id)
    for _ in range(MAX_THREAD_ROOT_HOPS):
        if pause_requested():
            return []
        ancestor = topmost_same_author_ancestor(cells, current_id, author)
        if ancestor is None or not ancestor.post_id or ancestor.post_id in visited_up:
            break
        visited_up.add(current_id)
        current_id = ancestor.post_id
        logging.info(
            "Found earlier thread post %s/%s/status/%s; checking for thread root.",
            ORIGIN,
            author,
            current_id,
        )
        cells = open_and_read(current_id)

    if current_id != start_id:
        logging.info(
            "Starting thread from top post %s/%s/status/%s", ORIGIN, author, current_id
        )

    # Phase 2: Walk downward through single linear same-author continuations.
    targets: list[PostTarget] = []
    visited: set[str] = set()
    scanned = 0
    while scanned < MAX_THREAD_POSTS and not pause_requested():
        post_url = f"{ORIGIN}/{author}/status/{current_id}"
        visited.add(current_id)
        scanned += 1
        focal_idx = find_focal_index(cells, current_id)
        if focal_idx is not None:
            target = target_from_thread_cell(
                cells[focal_idx], author, kind_filter=kind_filter
            )
            if target is not None:
                targets.append(target)
                logging.info("Thread post %d: %s", scanned, post_url)
            else:
                logging.info(
                    "Skipping thread post %d without matching media (%s); checking next reply.",
                    scanned,
                    post_url,
                )

        # Collect direct same-author reply clusters below the focal post.
        reply_heads: dict[str, ThreadCell] = {}
        clusters, reached_stop = direct_same_author_reply_clusters(
            cells, current_id, author
        )
        for cluster in clusters:
            head = cluster[0]
            if head.post_id and head.post_id not in visited:
                reply_heads.setdefault(head.post_id, head)

        for _ in range(THREAD_REPLY_SCROLLS):
            if len(reply_heads) > 1 or reached_stop or pause_requested():
                break
            before_y = page.evaluate("window.scrollY")
            page.evaluate("window.scrollBy(0, Math.floor(window.innerHeight * 0.8))")
            page.wait_for_timeout(1000)
            scrolled_cells = read_conversation_cells(page)
            more_clusters, reached_stop = direct_same_author_reply_clusters(
                scrolled_cells, current_id, author
            )
            for cluster in more_clusters:
                head = cluster[0]
                if head.post_id and head.post_id not in visited:
                    reply_heads.setdefault(head.post_id, head)
            if page.evaluate("window.scrollY") == before_y:
                break

        if not reply_heads:
            logging.info("Reached end of self-thread after %d post(s).", scanned)
            break
        if len(reply_heads) > 1:
            stop_msg = (
                f"Stopping thread download after {post_url}: "
                f"@{author} has {len(reply_heads)} separate direct replies."
            )
            logging.info("%s", stop_msg)
            progress.update("Scanning Thread", stop_msg)
            break
        next_id = next(iter(reply_heads))
        current_id = next_id
        if pause_requested():
            break
        progress.update(
            "Scanning Thread",
            f"Following thread continuation {ORIGIN}/{author}/status/{current_id}",
        )
        cells = open_and_read(current_id)

    if set_total:
        planned = (
            min(len(targets), args.max_posts)
            if args.max_posts is not None
            else len(targets)
        )
        progress.total_posts = planned
    logging.info(
        "Collected %d thread post(s) with media (%d post(s) scanned in thread).",
        len(targets),
        scanned,
    )
    return targets


def history_posts(
    page: Page,
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress,
) -> Iterator[PostTarget]:
    """Stream media posts from X's /i/history timeline as you scroll."""
    kind = MEDIA_TYPES[args.media_type]
    logging.info("Scanning History.")
    progress.update("Scanning History")
    open_target(page, HISTORY_URL, args.timeout, args.login_timeout)
    page.evaluate("window.scrollTo(0, 0)")
    yield from timeline_posts(
        page,
        None,
        args.timeout,
        pause_requested,
        kind=kind,
    )


def search_media_posts(
    page: Page,
    url: str,
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress,
) -> Iterator[PostTarget]:
    """Stream media posts from an X search f=media grid as you scroll."""
    kind = MEDIA_TYPES[args.media_type]
    logging.info("Scanning Search Media (%s).", search_query(url) or url)
    progress.update("Scanning Search Media")
    open_target(page, url, args.timeout, args.login_timeout)
    page.evaluate("window.scrollTo(0, 0)")

    tiles = page.locator(f"main a:has(> {TILE_BUTTON})")
    empty = page.get_by_text(
        re.compile(
            r"no results for|nothing to see here|no (?:posts|media|videos|photos) yet",
            re.I,
        )
    )
    tiles.or_(empty).first.wait_for(state="visible", timeout=args.timeout * 1000)

    def read_tiles() -> list[str]:
        return tiles.evaluate_all(READ_GRID_TILES_JS)

    seen: set[str] = set()
    for batch in scroll_batches(page, read_tiles, pause_requested):
        for link in batch:
            address = urlsplit(link)
            post = POST_PATH.fullmatch(address.path)
            if (
                address.hostname not in X_HOSTS
                or not post
                or post[3] not in ("photo", "video")
                or post[2] in seen
            ):
                continue
            if kind is not None and post[3] != kind:
                continue
            seen.add(post[2])
            tile = ORIGIN + address.path.rstrip("/")
            yield PostTarget(
                f"{ORIGIN}/{post[1]}/status/{post[2]}",
                (tile,),
                kind=kind,
                kinds=(post[3],),
                tile=tile,
            )


def expand_self_threads(
    targets: Iterator[PostTarget],
    detail_tab: Callable[[], Page],
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress,
    checkpoint: Checkpoint | None,
    inventory: profile_scan.LinkInventory | None = None,
) -> Iterator[PostTarget]:
    """Expand each unfinished media post into its linear same-author thread on the detail tab."""
    from playwright.sync_api import Error as PlaywrightError

    seen_ids: set[str] = set()
    for item in targets:
        if pause_requested():
            return
        post_id = item.url.rsplit("/", 1)[1]
        if post_id in seen_ids:
            continue
        if checkpoint and checkpoint.is_complete(post_id, item.kind):
            seen_ids.add(post_id)
            yield item
            continue
        try:
            thread_targets = discover_self_thread(
                detail_tab(),
                item.url,
                args,
                pause_requested,
                progress,
                set_total=False,
            )
        except SignInRequired:
            raise
        except (RuntimeError, PlaywrightError) as err:
            logging.warning(
                "Could not inspect thread for %s (%s); downloading post alone.",
                item.url,
                str(err).partition("\n")[0],
            )
            thread_targets = [item]
        if not thread_targets:
            thread_targets = [item]
        for thread_item in thread_targets:
            tid = thread_item.url.rsplit("/", 1)[1]
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            if inventory is not None:
                inventory.remember([thread_item.url])
            yield thread_item


def run(
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress | None = None,
) -> int:
    from playwright.sync_api import sync_playwright

    target = args.url
    progress = progress if progress is not None else RunProgress(target)
    progress.update("Starting", "Connecting to visible Chrome.")

    endpoint, _ = media_downloader.ensure_chrome(
        args.chrome_bin, args.profile_dir, "127.0.0.1", args.cdp_port
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(
            endpoint, is_local=True, timeout=10000
        )
        media_downloader.restore_default_download_behavior(browser)
        context = browser.contexts[0]

        from playwright.sync_api import Error as PlaywrightError

        def _on_console(msg: object) -> None:
            try:
                text = msg.text  # type: ignore[attr-defined]
                msg_type = msg.type  # type: ignore[attr-defined]
                browser_log.info("[console.%s] %s", msg_type, text)
                if "[mediadownloader]" in text:
                    logging.info("[browser] %s", text)
            except PlaywrightError:
                logging.debug(
                    "Failed to capture browser console message", exc_info=True
                )

        def _on_weberror(err: object) -> None:
            browser_log.error("[pageerror] %s", err.error)  # type: ignore[attr-defined]

        context.on("console", _on_console)
        context.on("weberror", _on_weberror)
        ready, message = verify_media_downloader_extension(
            context, args.extension_dir, reload_extension=args.reload_chrome_extension
        )
        if not ready:
            raise RuntimeError(message)
        logging.info(message)
        if args.setup_only:
            open_target(context.new_page(), target, args.timeout)
            progress.update("Ready", "Chrome is open. Sign in to X if prompted.")
            return 0

        if HISTORY_PATH.fullmatch(urlsplit(target).path):
            with (
                history_checkpoint(args.state_dir, fresh=args.fresh) as checkpoint,
                ExitStack() as stack,
            ):
                tabs = profile_scan.ProfileTabs(context, stack)
                timeline = tabs.listing
                logging.info("Opened the X history listing tab.")
                logging.info("History progress: %s", checkpoint.path)
                thread_label = ", thread" if getattr(args, "thread", False) else ""
                progress.scope = f"history, {args.media_type}, as-you-go{thread_label}"
                inv_path = args.state_dir / "x_history.txt"
                legacy_inv = sorted(
                    p for p in args.state_dir.glob("x_history_*.txt") if p != inv_path
                )
                inventory = profile_scan.LinkInventory(
                    inv_path, legacy_paths=legacy_inv
                )
                logging.info("Link inventory: %s", inv_path)

                def history_discovered() -> Iterator[PostTarget]:
                    for item in history_posts(
                        timeline, args, pause_requested, progress
                    ):
                        inventory.remember([item.url])
                        yield item

                queue: Iterator[PostTarget] = history_discovered()
                if getattr(args, "thread", False):
                    queue = expand_self_threads(
                        queue,
                        tabs.detail,
                        args,
                        pause_requested,
                        progress,
                        checkpoint,
                        inventory,
                    )
                return download_posts(
                    timeline,
                    queue,
                    args,
                    pause_requested,
                    checkpoint=checkpoint,
                    progress=progress,
                    detail_tab=tabs.detail,
                )

        if (query := search_query(target)) is not None:
            with (
                search_checkpoint(
                    args.state_dir, query, fresh=args.fresh
                ) as checkpoint,
                ExitStack() as stack,
            ):
                tabs = profile_scan.ProfileTabs(context, stack)
                timeline = tabs.listing
                logging.info("Opened the X search media listing tab.")
                logging.info("Search progress: %s", checkpoint.path)
                thread_label = ", thread" if getattr(args, "thread", False) else ""
                progress.scope = (
                    f"search, {args.media_type}, {args.scan_mode}{thread_label}"
                )
                key = search_key(query)
                inv_path = args.state_dir / f"x_search_{key}.txt"
                legacy_inv = sorted(
                    p
                    for p in args.state_dir.glob(f"x_search_{key}_*.txt")
                    if p != inv_path
                )
                inventory = profile_scan.LinkInventory(
                    inv_path, legacy_paths=legacy_inv
                )
                logging.info("Link inventory: %s", inv_path)

                def search_discovered() -> Iterator[PostTarget]:
                    for item in search_media_posts(
                        timeline, target, args, pause_requested, progress
                    ):
                        inventory.remember([item.url])
                        yield item

                queue = profile_scan.sequence(
                    search_discovered(),
                    args.scan_mode,
                    lambda: timeline.goto("about:blank"),
                    pause_requested,
                )
                if args.scan_mode == "full-first":
                    collected = list(queue)
                    if not pause_requested():
                        discovered_posts = {
                            item.url.rsplit("/", 1)[1] for item in collected
                        }
                        pending_posts = {
                            item.url.rsplit("/", 1)[1]
                            for item in collected
                            if not checkpoint.is_complete(
                                item.url.rsplit("/", 1)[1], item.kind
                            )
                        }
                        planned = (
                            min(len(pending_posts), args.max_posts)
                            if args.max_posts is not None
                            else len(pending_posts)
                        )
                        progress.total_posts = planned
                        already_done = len(discovered_posts) - len(pending_posts)
                        if already_done:
                            logging.info(
                                "Collected %s post(s): %s to download, %s already completed.",
                                len(discovered_posts),
                                planned,
                                already_done,
                            )
                        else:
                            logging.info(
                                "Collected %s post(s) (%s to download).",
                                len(discovered_posts),
                                planned,
                            )
                    queue = iter(collected)
                if getattr(args, "thread", False):
                    queue = expand_self_threads(
                        queue,
                        tabs.detail,
                        args,
                        pause_requested,
                        progress,
                        checkpoint,
                        inventory,
                    )
                return download_posts(
                    timeline,
                    queue,
                    args,
                    pause_requested,
                    checkpoint=checkpoint,
                    progress=progress,
                    detail_tab=tabs.detail if args.scan_mode == "as-you-go" else None,
                )

        post_match = POST_PATH.fullmatch(urlsplit(target).path)
        if post_match:
            if getattr(args, "thread", False):
                with profile_scan.working_tab(context) as page:
                    targets = discover_self_thread(
                        page, target, args, pause_requested, progress
                    )
                    return download_posts(
                        page,
                        iter(targets),
                        args,
                        pause_requested,
                        progress=progress,
                    )
            post = PostTarget(
                f"{ORIGIN}/{post_match[1]}/status/{post_match[2]}",
                kind=MEDIA_TYPES[args.media_type],
            )
            attachment = (
                (post_match[3], int(post_match[4]) - 1) if post_match[4] else None
            )
            with profile_scan.working_tab(context) as page:
                return download_posts(
                    page,
                    iter((post,)),
                    args,
                    pause_requested,
                    attachment=attachment,
                    progress=progress,
                )

        profile = PROFILE_PATH.fullmatch(urlsplit(target).path)
        assert profile is not None
        handle = profile[1]
        with (
            profile_checkpoint(args.state_dir, handle, fresh=args.fresh) as checkpoint,
            ExitStack() as stack,
        ):
            tabs = profile_scan.ProfileTabs(context, stack)
            timeline = tabs.listing
            logging.info("Opened the X profile listing tab.")
            logging.info("Profile progress: %s", checkpoint.path)
            progress.scope = f"{args.scan_source}, {args.media_type}, {args.scan_mode}"
            posts = profile_posts(timeline, handle, args, pause_requested, progress)
            inv_path = args.state_dir / f"x_posts_{handle.casefold()}.txt"
            legacy_inv = sorted(
                p
                for p in args.state_dir.glob(f"x_{handle.casefold()}_*.txt")
                if p != inv_path
            )
            inventory = profile_scan.LinkInventory(inv_path, legacy_paths=legacy_inv)
            logging.info("Link inventory: %s", inv_path)

            def discovered() -> Iterator[PostTarget]:
                for item in posts:
                    inventory.remember([item.url])
                    yield item

            queue: Iterator[PostTarget] = profile_scan.sequence(
                discovered(),
                args.scan_mode,
                lambda: timeline.goto("about:blank"),
                pause_requested,
            )
            if args.scan_mode == "full-first":
                collected = list(queue)
                if not pause_requested():
                    discovered_posts = {
                        item.url.rsplit("/", 1)[1] for item in collected
                    }
                    pending_posts = {
                        item.url.rsplit("/", 1)[1]
                        for item in collected
                        if not checkpoint.is_complete(
                            item.url.rsplit("/", 1)[1], item.kind
                        )
                    }
                    planned = (
                        min(len(pending_posts), args.max_posts)
                        if args.max_posts is not None
                        else len(pending_posts)
                    )
                    progress.total_posts = planned
                    already_done = len(discovered_posts) - len(pending_posts)
                    if already_done:
                        logging.info(
                            "Collected %s post(s): %s to download, %s already completed.",
                            len(discovered_posts),
                            planned,
                            already_done,
                        )
                    else:
                        logging.info(
                            "Collected %s post(s) (%s to download).",
                            len(discovered_posts),
                            planned,
                        )
                queue = iter(collected)
            return download_posts(
                timeline,
                queue,
                args,
                pause_requested,
                checkpoint=checkpoint,
                progress=progress,
                detail_tab=tabs.detail if args.scan_mode == "as-you-go" else None,
            )


def main(argv: list[str] | None = None) -> int:
    media_downloader.load_dotenv(media_downloader.DEFAULT_ENV_FILE)
    parser = argparse.ArgumentParser(description=__doc__)
    add_reload_argument(parser)
    parser.add_argument(
        "--url",
        default=os.getenv("X_URL"),
        help="X profile, search (/search?q=...), history (/i/history), post, or attachment URL",
    )
    parser.add_argument(
        "--limit", type=int, help="maximum number of media files to save"
    )
    parser.add_argument(
        "--include-reposts",
        action="store_true",
        help="include reposted photos and videos from the account's Posts tab",
    )
    parser.add_argument(
        "--thread",
        action="store_true",
        help="walk to the top of a same-author post thread and download linear replies until branching",
    )
    # Accept the older CLI switches so existing commands still run.
    tab_mode = parser.add_mutually_exclusive_group()
    tab_mode.add_argument("--single-tab", action="store_true", help=argparse.SUPPRESS)
    tab_mode.add_argument("--separate-tab", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--max-posts",
        type=int,
        help="maximum number of unfinished posts to attempt this run",
    )
    add_media_arguments(parser)
    add_pacing_arguments(parser)
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=media_downloader.DEFAULT_STATE_DIR,
        help="directory for per-profile progress (default: .state next to this script)",
    )
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="back up and reset the saved checkpoint for this profile",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=os.getenv("X_CDP_PORT") or DEFAULT_PORT,
        help="Chrome debugging port (X_CDP_PORT or 9223)",
    )
    parser.add_argument(
        "--profile-dir",
        type=Path,
        default=os.getenv("X_CHROME_PROFILE_DIR")
        or os.getenv("CHROME_PROFILE_DIR")
        or DEFAULT_PROFILE,
        help="Chrome profile directory (X_CHROME_PROFILE_DIR or CHROME_PROFILE_DIR)",
    )
    parser.add_argument(
        "--webhook-url",
        default=(
            (os.getenv("X_DISCORD_WEBHOOK_URL") or "").strip()
            or (os.getenv("DISCORD_WEBHOOK_URL") or "").strip()
        ),
        help="optional Discord webhook (X_DISCORD_WEBHOOK_URL or DISCORD_WEBHOOK_URL)",
    )
    parser.add_argument(
        "--extension-dir",
        type=Path,
        help="unpacked Media Downloader folder (overrides EXTENSION_DIR)",
    )
    parser.add_argument("--chrome-bin", default="google-chrome")
    parser.add_argument(
        "--timeout",
        type=int,
        default=45,
        help="seconds to wait for a page or save (default 45)",
    )
    parser.add_argument(
        "--login-timeout",
        type=int,
        default=300,
        help="seconds to allow for manual login (default 300)",
    )
    parser.add_argument(
        "--setup-only",
        action="store_true",
        help="open Chrome and load the extension without downloading",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=DEFAULT_LOG_FILE,
        help=f"session log file, overwritten each run (default: {DEFAULT_LOG_FILE})",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=DEFAULT_SUMMARY_FILE,
        help=f"write live progress to this text file (default: {DEFAULT_SUMMARY_FILE})",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="enable debug logging and browser console output in the terminal",
    )
    parser.add_argument("--no-console-log", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--pause-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.url:
        parser.error("provide --url or set X_URL in .env")
    try:
        args.url = normalize_target(args.url)
        args.pacing = DownloadPacing.from_env(os.environ, args)
    except ValueError as err:
        parser.error(str(err))
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.max_posts is not None and args.max_posts < 1:
        parser.error("--max-posts must be at least 1")
    is_history = HISTORY_PATH.fullmatch(urlsplit(args.url).path) is not None
    is_search = is_search_url(args.url)
    is_profile = profile_handle(args.url) is not None
    if args.fresh and (args.setup_only or not (is_profile or is_history or is_search)):
        parser.error("--fresh requires a profile, search, or /i/history download run")
    if is_history and args.scan_mode != "as-you-go":
        parser.error("/i/history only supports --scan-mode as-you-go")
    post_target = POST_PATH.fullmatch(urlsplit(args.url).path)
    if args.thread and (
        args.setup_only
        or not (
            is_history
            or is_search
            or (post_target is not None and post_target[3] is None)
        )
    ):
        parser.error(
            "--thread requires a direct post URL (without /photo/N or /video/N), search URL, or /i/history"
        )
    if not 1 <= args.cdp_port <= 65535:
        parser.error("--cdp-port must be between 1 and 65535")
    if args.timeout < 1 or args.login_timeout < 1:
        parser.error("timeouts must be at least 1 second")
    args.profile_dir = args.profile_dir.expanduser()
    args.extension_dir = extension_directory(args.extension_dir, DEFAULT_EXTENSION)
    args.state_dir = args.state_dir.expanduser()

    from playwright.sync_api import Error as PlaywrightError

    configure_logging(
        args.log_file.expanduser(),
        verbose=args.verbose,
        console=not args.no_console_log,
        append=args.no_console_log,
    )
    if args.single_tab and args.scan_mode == "as-you-go" and is_profile:
        logging.warning(
            "Scan as you go now keeps a listing tab and opens a detail tab when needed."
        )
    if not args.setup_only:
        if (args.webhook_url or "").strip():
            logging.info("Discord notifications: enabled")
        else:
            logging.info("Discord webhook not configured; skipping notifications.")
    progress = RunProgress(
        args.url, args.summary_file.expanduser() if args.summary_file else None
    )
    paused = False

    def request_pause(_signum: int, _frame: object) -> None:
        nonlocal paused
        if paused:
            raise KeyboardInterrupt
        paused = True
        timestamp = time.strftime("%H:%M:%S")
        os.write(
            2,
            f"{timestamp} INFO Pause requested. Finishing the current download.\n".encode(),
        )

    is_profile_run = not args.setup_only and is_profile
    is_history_run = not args.setup_only and is_history
    is_search_run = not args.setup_only and is_search
    is_pausable_run = bool(
        is_profile_run
        or is_history_run
        or is_search_run
        or (not args.setup_only and args.thread)
    )
    pause_file = (
        args.pause_file.expanduser() if args.pause_file and is_pausable_run else None
    )

    def pause_requested() -> bool:
        return paused or (pause_file is not None and pause_file.exists())

    def stop_run(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    old_handler = (
        signal.signal(signal.SIGINT, request_pause) if is_pausable_run else None
    )
    old_term_handler = signal.signal(signal.SIGTERM, stop_run)
    try:
        return run(args, pause_requested, progress)
    except (SignInRequired, UnconfirmedDownload) as err:
        logging.error("%s", err)
        progress.update("Failed", str(err))
        notify_discord(args, f"⚠️ {str(err).partition(chr(10))[0]}")
        return 1
    except (OSError, PlaywrightError, RuntimeError) as err:
        logging.error("%s", err)
        progress.update("Failed", str(err))
        notify_discord(
            args,
            f"❌ X media automation stopped with an error: {type(err).__name__}: "
            f"{str(err).partition(chr(10))[0]}",
        )
        return 1
    except KeyboardInterrupt:
        progress.update("Stopped", "You can rerun the same profile to continue.")
        return 130
    finally:
        if not progress.finalized:
            progress.update("Stopped", "You can rerun the same profile to continue.")
        signal.signal(signal.SIGTERM, old_term_handler)
        if old_handler is not None:
            signal.signal(signal.SIGINT, old_handler)


if __name__ == "__main__":
    raise SystemExit(main())
