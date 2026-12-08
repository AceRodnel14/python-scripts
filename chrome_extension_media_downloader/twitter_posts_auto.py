#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.64.1"]
# ///
"""Download photos and videos from X posts with Media Downloader in visible Chrome."""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import re
import shutil
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import urlsplit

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

DEFAULT_PORT = 9223
DEFAULT_PROFILE = Path.home() / ".mediadownloader-x-chrome-profile"
DEFAULT_EXTENSION = Path.home() / "chrome-extensions/media-downloader"
X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
ORIGIN = "https://x.com"
HANDLE = r"[a-zA-Z0-9_]{1,15}"
PROFILE_PATH = re.compile(rf"/({HANDLE})(?:/media)?/?")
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
    const media = [...article.querySelectorAll(mediaSelector)].filter(link =>
        postId(link) === id && !inPreview(link)
    );
    const mainVideo = [...article.querySelectorAll('video, [data-testid="videoPlayer"]')]
        .some(video => !inPreview(video));
    const postLink = media[0] || (mainVideo && postId(canonical) === id && canonical);
    if (!postLink) return [id, [], null, null, []];
    const kinds = new Set(media.map(link => link.pathname.includes('/video/') ? 'video' : 'photo'));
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
    return [id, media.map(link => link.href), repost ? (reposter?.href || '') : null, postLink.href, [...kinds]];
})"""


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
        return cls(**{name: getattr(args, name) for name in PACING_ARGUMENTS})


DEFAULT_PACING = DownloadPacing()


def add_pacing_arguments(parser: argparse.ArgumentParser) -> None:
    for name, description in PACING_ARGUMENTS.items():
        default = getattr(DEFAULT_PACING, name)
        parser.add_argument(
            f"--{name.replace('_', '-')}",
            type=int,
            default=default,
            help=f"{description} (default {default})",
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
    attempted: int = 0
    skipped: int = 0
    failures: int = 0
    first_saved_post: str | None = None
    last_saved_post: str | None = None
    results: list[str] = field(default_factory=list)
    scope: str = ""
    unfinished: set[tuple[str, str | None]] = field(default_factory=set)
    total_posts: int | None = None

    def counts(self) -> str:
        return (
            f"Saved {self.saved} media file(s) from {self.attempted} attempted post(s), "
            f"skipped {self.skipped} completed post(s), {self.failures} failure(s)."
        )

    def update(self, status: str, detail: str = "") -> None:
        if self.path is None:
            return
        attempted = (
            f"{self.attempted} of {self.total_posts}"
            if self.total_posts is not None
            else str(self.attempted)
        )
        text = (
            f"Status: {status}\nTarget: {self.url}\n\n"
            f"Media files saved: {self.saved}\nPosts attempted: {attempted}\n"
            f"Completed posts skipped: {self.skipped}\nFailures: {self.failures}\n"
        )
        if self.scope:
            text += f"Profile scan: {self.scope}\nUnfinished selections attempted: {len(self.unfinished)}\n"
        if self.first_saved_post:
            text += (
                f"First post saved: {self.first_saved_post}\n"
                f"Last post saved: {self.last_saved_post}\n"
            )
        if detail:
            text += f"\n{detail}\n"
        if self.results:
            text += "\nResults\n" + "\n".join(self.results) + "\n"
        try:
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
    return folder / f"x_photos_{handle.casefold()}.json"


def read_checkpoint(path: Path) -> Checkpoint | None:
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as err:
        raise RuntimeError(f"Could not read checkpoint {path}.") from err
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
        raise RuntimeError(f"Invalid checkpoint data in {path}.")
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
        raise RuntimeError(f"Invalid media checkpoint data in {path}.")
    if not isinstance(completed_kinds, dict) or any(
        not key.isascii()
        or not key.isdigit()
        or not isinstance(kinds, list)
        or any(kind not in ("photo", "video") for kind in kinds)
        for key, kinds in completed_kinds.items()
    ):
        raise RuntimeError(f"Invalid media types in {path}.")
    expected = stored.get("expected", {})
    if not isinstance(expected, dict) or any(
        not key.isascii() or not key.isdigit() or type(count) is not int or count < 1
        for key, count in expected.items()
    ):
        raise RuntimeError(f"Invalid expected media counts in {path}.")
    return Checkpoint(path, posts, media, completed_kinds, expected)


@contextmanager
def profile_checkpoint(
    state_dir: Path, handle: str, *, fresh: bool = False
) -> Iterator[Checkpoint]:
    path = checkpoint_path(handle, state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as err:
            raise RuntimeError(f"A download is already running for @{handle}.") from err
        previous = None if fresh else read_checkpoint(path)
        checkpoint = previous or Checkpoint(path, {})
        if fresh and path.exists():
            backup = path.with_name(
                f"{path.stem}.before-fresh-{time.time_ns()}{path.suffix}"
            )
            with path.open("rb") as existing, backup.open("xb") as archived:
                shutil.copyfileobj(existing, archived)
            logging.info("Saved previous progress to %s", backup)
            checkpoint.save()
        yield checkpoint


def normalize_target(url: str) -> str:
    target = urlsplit(url.strip())
    if target.scheme not in {"http", "https"} or target.netloc.lower() not in X_HOSTS:
        raise ValueError(
            "Pass an https://x.com or https://twitter.com profile, post, photo, or video URL."
        )

    post = POST_PATH.fullmatch(target.path)
    if post:
        return ORIGIN + target.path.rstrip("/")
    profile = PROFILE_PATH.fullmatch(target.path)
    if profile and profile[1].lower() not in NON_PROFILE_PATHS:
        return f"{ORIGIN}/{profile[1]}"
    raise ValueError("Pass an X profile, post, /photo/N, or /video/N URL.")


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
    handle: str,
    timeout: float,
    pause_requested: Callable[[], bool],
    *,
    include_reposts: bool = False,
    kind: str | None = None,
) -> Iterator[PostTarget]:
    articles = page.locator(TIMELINE_POST)
    empty = page.get_by_text(
        re.compile(
            r"hasn[’']t (?:posted|shared)|no (?:posts|media|videos|photos) yet", re.I
        )
    )
    articles.or_(empty).first.wait_for(state="visible", timeout=timeout * 1000)

    def read_articles() -> list[
        tuple[str | None, list[str], str | None, str | None, list[str]]
    ]:
        return articles.evaluate_all(TIMELINE_MEDIA, MEDIA_LINK)

    expected_handle = handle.casefold()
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


def photo_grid_posts(
    page: Page, handle: str, timeout: float, pause_requested: Callable[[], bool]
) -> Iterator[PostTarget]:
    tiles = page.locator(f"a:has(> {TILE_BUTTON})")
    empty = page.get_by_text(
        re.compile(r"hasn[’']t (?:posted|shared)|no (?:media|photos) yet", re.I)
    )
    tiles.or_(empty).first.wait_for(state="visible", timeout=timeout * 1000)

    def read_tiles() -> list[str]:
        return tiles.evaluate_all("links => links.map(link => link.href)")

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


def click_download(page: Page, button: Locator, timeout: float) -> DownloadResult:
    button.wait_for(state="visible", timeout=timeout * 1000)
    media_downloader.install_toast_observer(page)
    before = media_downloader.read_toast(page).seq
    # The X viewer backdrop can intercept pointer input to the extension button.
    button.evaluate("button => button.click()", timeout=timeout * 1000)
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


def scan_button(page: Page, target: PostTarget, post_id: str) -> Locator | None:
    if target.tile:
        path = urlsplit(target.tile).path
        return (
            page.locator(f'a[href$="{path}"], a[href*="{path}?"], a[href$="{path}/"]')
            .filter(has=page.locator(TILE_BUTTON))
            .first.locator(TILE_BUTTON)
        )
    article = post_article(page, post_id, in_timeline=True)
    return article.locator(POST_BUTTON).first if article is not None else None


def notify_discord(args: argparse.Namespace, status: str, detail: str) -> None:
    if args.setup_only or not args.webhook_url:
        return
    try:
        media_downloader.send_discord(
            args.webhook_url, f"X media download {status}\n{args.url}\n{detail[:1400]}"
        )
    except ValueError:
        logging.warning("Discord webhook URL is invalid.")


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

    def attempt(button: Locator) -> DownloadResult | None:
        if before_click():
            return None
        try:
            result = click_download(page, button, args.timeout)
        except PlaywrightError as err:
            result = DownloadResult(0, 0, str(err).partition("\n")[0])
        if result.saved:
            progress.saved += result.saved
            progress.first_saved_post = progress.first_saved_post or post
            progress.last_saved_post = post
        logging.log(
            logging.INFO
            if result.total and result.saved == result.total
            else logging.WARNING,
            "%s %s",
            post,
            result.text,
        )
        progress.record(f"{post}: {result.text}")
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
        if exact is None and (
            target.tile or not items or kind is not None or args.limit is not None
        ):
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
        exact is not None and all(item.kind == kind for item in exact)
    )
    fits = remaining is None or (exact is not None and len(exact) <= remaining)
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
        result = attempt(button)
        if result is None:
            return
        remember_size(result.total)
        if (
            result.total >= expected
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
            if not result.total and kind is None and items:
                result = attempt(button)
                if result is None:
                    return
                remember_size(result.total)
                if (
                    result.total >= expected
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
            logging.error(
                "Found only %s of %s attachment links for %s.",
                len(items),
                expected,
                post,
            )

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
            result = attempt(page.locator(VIEWER_BUTTON).first)
        except PlaywrightError as err:
            progress.failures += 1
            logging.error(
                "Could not open %s: %s", item.url, str(err).partition("\n")[0]
            )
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
        progress.record(f"{post}: attachment count unconfirmed. Kept for retry.")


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
    progress.update("Scanning", "Looking for unfinished posts.")
    pacing: DownloadPacing = args.pacing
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
    notify_discord(args, status, summary)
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

        post_match = POST_PATH.fullmatch(urlsplit(target).path)
        if post_match:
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
            inventories: dict[str, profile_scan.LinkInventory] = {}

            def discovered() -> Iterator[PostTarget]:
                for item in posts:
                    scope = f"{args.scan_source}_{item.kind or 'both'}"
                    if args.scan_source == "posts" and args.include_reposts:
                        scope += "_with_reposts"
                    if scope not in inventories:
                        path = args.state_dir / f"x_{handle.casefold()}_{scope}.txt"
                        inventories[scope] = profile_scan.LinkInventory(path)
                        logging.info("Link inventory: %s", path)
                    inventories[scope].remember([item.url])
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
        "--url", default=os.getenv("X_URL"), help="X profile, post, or attachment URL"
    )
    parser.add_argument(
        "--limit", type=int, help="maximum number of media files to save"
    )
    parser.add_argument(
        "--include-reposts",
        action="store_true",
        help="include reposted photos and videos from the account's Posts tab",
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
        default=os.getenv("X_DISCORD_WEBHOOK_URL") or os.getenv("DISCORD_WEBHOOK_URL"),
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
        "--summary-file", type=Path, help="write live progress to this text file"
    )
    parser.add_argument("--pause-file", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.url:
        parser.error("provide --url or set X_URL in .env")
    try:
        args.url = normalize_target(args.url)
        args.pacing = DownloadPacing.from_args(args)
    except ValueError as err:
        parser.error(str(err))
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.max_posts is not None and args.max_posts < 1:
        parser.error("--max-posts must be at least 1")
    if args.fresh and (
        args.setup_only or not PROFILE_PATH.fullmatch(urlsplit(args.url).path)
    ):
        parser.error("--fresh requires a profile download run")
    if not 1 <= args.cdp_port <= 65535:
        parser.error("--cdp-port must be between 1 and 65535")
    if args.timeout < 1 or args.login_timeout < 1:
        parser.error("timeouts must be at least 1 second")
    args.profile_dir = args.profile_dir.expanduser()
    args.extension_dir = extension_directory(args.extension_dir, DEFAULT_EXTENSION)
    args.state_dir = args.state_dir.expanduser()

    from playwright.sync_api import Error as PlaywrightError

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    if (
        args.single_tab
        and args.scan_mode == "as-you-go"
        and PROFILE_PATH.fullmatch(urlsplit(args.url).path)
    ):
        logging.warning(
            "Scan as you go now keeps a listing tab and opens a detail tab when needed."
        )
    progress = RunProgress(
        args.url, args.summary_file.expanduser() if args.summary_file else None
    )
    paused = False

    def request_pause(_signum: int, _frame: object) -> None:
        nonlocal paused
        if paused:
            raise KeyboardInterrupt
        paused = True
        timestamp = (
            datetime.now().isoformat(sep=" ", timespec="milliseconds").replace(".", ",")
        )
        os.write(
            2,
            f"{timestamp} INFO Pause requested. Finishing the current download.\n".encode(),
        )

    is_profile_run = not args.setup_only and PROFILE_PATH.fullmatch(
        urlsplit(args.url).path
    )
    pause_file = (
        args.pause_file.expanduser() if args.pause_file and is_profile_run else None
    )

    def pause_requested() -> bool:
        return paused or (pause_file is not None and pause_file.exists())

    def stop_run(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    old_handler = (
        signal.signal(signal.SIGINT, request_pause) if is_profile_run else None
    )
    old_term_handler = signal.signal(signal.SIGTERM, stop_run)
    try:
        return run(args, pause_requested, progress)
    except (OSError, PlaywrightError, RuntimeError) as err:
        logging.error("%s", err)
        progress.update("Failed", str(err))
        notify_discord(args, "failed", str(err).partition("\n")[0])
        return 1
    except KeyboardInterrupt:
        progress.update("Stopped", "You can rerun the same profile to continue.")
        return 130
    finally:
        signal.signal(signal.SIGTERM, old_term_handler)
        if old_handler is not None:
            signal.signal(signal.SIGINT, old_handler)


if __name__ == "__main__":
    raise SystemExit(main())
