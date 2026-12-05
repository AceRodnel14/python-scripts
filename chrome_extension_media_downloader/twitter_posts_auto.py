#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.64.1"]
# ///
"""Download photos from X posts with Media Downloader in visible Chrome."""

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
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import urlsplit

if __package__:
    from . import ig_posts_auto as media_downloader
else:
    import ig_posts_auto as media_downloader

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page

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
GRID_LINK = 'a:has(> .md-download-btn[data-md-kind="tile"])'
TIMELINE_POST = 'main article:has(.md-download-btn[data-md-kind="post"])'
SCROLL_WAIT_SECONDS = 10
MAIN_POST = 'article[tabindex="-1"], [tabindex="-1"] > article'
PHOTO_LINK = 'a[href*="/status/"][href*="/photo/"]'
VIEWER_BUTTON = '.md-download-btn[data-md-kind="viewer"]:visible'
VIEWER_PHOTO = (
    '[role="dialog"] img[src*="pbs.twimg.com/media/"]:not(article img):visible'
)
ScrollItem = TypeVar("ScrollItem")

TIMELINE_PHOTOS = r"""(articles, photoSelector) => articles.map(article => {
    const postId = link => link?.pathname.match(/\/status\/([0-9]+)(?:\/|$)/)?.[1];
    const reply = article.querySelector('[data-engagement-action="reply"] a[href]');
    const timestamp = article.querySelector('a[href*="/status/"]:has(time)');
    const analytics = article.querySelector('a[href$="/analytics"]');
    const id = (reply && new URL(reply.href).searchParams.get('in_reply_to')) ||
        postId(timestamp) || postId(analytics);
    const photos = [...article.querySelectorAll(photoSelector)].filter(link => postId(link) === id);
    if (!photos.length) return [id, [], null];

    const authorPath = photos[0].pathname.split('/status/')[0].toLowerCase();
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
    return [id, photos.map(link => link.href), repost ? (reposter?.href || '') : null];
})"""


class SignInRequired(RuntimeError):
    """The browser is waiting for a manual X sign-in."""


@dataclass(frozen=True)
class PostTarget:
    url: str
    expects_photo: bool


PACING_ARGUMENTS = {
    "batch_size": "posts to attempt per batch",
    "item_delay_min": "minimum seconds between photo attempts",
    "item_delay_max": "maximum seconds between photo attempts",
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
            raise ValueError("Photo delay must satisfy 0 ≤ minimum ≤ maximum seconds.")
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


@dataclass
class RunProgress:
    url: str
    path: Path | None = None
    saved: int = 0
    attempted: int = 0
    skipped: int = 0
    failures: int = 0
    results: list[str] = field(default_factory=list)

    def counts(self) -> str:
        return (
            f"Saved {self.saved} photo(s) from {self.attempted} attempted post(s), "
            f"skipped {self.skipped} completed post(s), {self.failures} failure(s)."
        )

    def update(self, status: str, detail: str = "") -> None:
        if self.path is None:
            return
        text = (
            f"Status: {status}\nTarget: {self.url}\n\n"
            f"Photos saved: {self.saved}\nPosts attempted: {self.attempted}\n"
            f"Completed posts skipped: {self.skipped}\nFailures: {self.failures}\n"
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
    # A list tracks confirmed photo indexes for a partial post; null marks a finished post.
    posts: dict[str, list[str] | None]

    def save(self) -> None:
        media_downloader.save_checkpoint(self.path, {"posts": self.posts})


def checkpoint_path(handle: str, state_dir: Path | None = None) -> Path:
    folder = state_dir if state_dir is not None else media_downloader.DEFAULT_STATE_DIR
    return folder / f"x_photos_{handle.casefold()}.json"


def read_checkpoint(path: Path) -> dict[str, list[str] | None] | None:
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError as err:
        raise RuntimeError(f"Could not read checkpoint {path}.") from err
    posts = stored.get("posts") if isinstance(stored, dict) else None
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
    return posts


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
        checkpoint = Checkpoint(path, {} if fresh else read_checkpoint(path) or {})
        if fresh and path.exists():
            backup = path.with_name(
                f"{path.stem}.before-fresh-{time.time_ns()}{path.suffix}"
            )
            with path.open("rb") as existing, backup.open("xb") as archived:
                shutil.copyfileobj(existing, archived)
            print(f"Saved previous progress to {backup}", flush=True)
            checkpoint.save()
        yield checkpoint


def normalize_target(url: str) -> str:
    target = urlsplit(url.strip())
    if target.scheme not in {"http", "https"} or target.netloc.lower() not in X_HOSTS:
        raise ValueError(
            "Pass an https://x.com or https://twitter.com profile, post, or photo URL."
        )

    post = POST_PATH.fullmatch(target.path)
    if post and post[3] != "video":
        return ORIGIN + target.path.rstrip("/")
    profile = PROFILE_PATH.fullmatch(target.path)
    if profile and profile[1].lower() not in NON_PROFILE_PATHS:
        return f"{ORIGIN}/{profile[1]}/media?filter=photo"
    raise ValueError("Pass an X profile, post, or /photo/N URL.")


def requires_sign_in(page: Page) -> bool:
    return bool(LOGIN_URL.match(page.url)) or (
        page.get_by_role("dialog")
        .get_by_text(
            re.compile(r"don['’]t miss what['’]s happening|sign in to x", re.I)
        )
        .first.is_visible()
    )


def wait_for_sign_in(page: Page, timeout: int) -> None:
    print("Sign in to X in the Chrome window. Waiting for you to finish…", flush=True)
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


def open_photo(
    page: Page, post: str, photo: str, timeout: float, login_timeout: int
) -> None:
    photo_path = urlsplit(photo).path
    links = page.locator(MAIN_POST).locator(
        f'a[href$="{photo_path}"], a[href*="{photo_path}?"], a[href$="{photo_path}/"]'
    )
    for _ in range(2):
        if (
            urlsplit(page.url).path.casefold().rstrip("/")
            != urlsplit(post).path.casefold()
        ):
            open_target(page, post, timeout, login_timeout)
        links.first.click(timeout=timeout * 1000)
        page.wait_for_timeout(1200)
        if not requires_sign_in(page):
            return
        wait_for_sign_in(page, login_timeout)
        open_target(page, post, timeout)
    raise SignInRequired("X still asks for sign-in when opening this photo.")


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


def grid_posts(
    page: Page, handle: str, timeout: float, pause_requested: Callable[[], bool]
) -> Iterator[PostTarget]:
    grid_links = page.locator(GRID_LINK)
    empty = page.get_by_text(
        re.compile(
            r"hasn[’']t (?:posted|shared) (?:any )?(?:photos|media)|no (?:photos|media) yet",
            re.I,
        )
    )
    grid_links.or_(empty).first.wait_for(state="visible", timeout=timeout * 1000)

    def read_links() -> list[str]:
        return grid_links.evaluate_all("links => links.map(link => link.href)")

    seen: set[str] = set()
    for links in scroll_batches(page, read_links, pause_requested):
        for link in links:
            address = urlsplit(link)
            post = POST_PATH.fullmatch(address.path)
            if (
                address.hostname in X_HOSTS
                and post
                and post[1].casefold() == handle.casefold()
                and post[2] not in seen
            ):
                seen.add(post[2])
                yield PostTarget(
                    f"{ORIGIN}/{post[1]}/status/{post[2]}", post[3] == "photo"
                )


def timeline_posts(
    page: Page, handle: str, timeout: float, pause_requested: Callable[[], bool]
) -> Iterator[PostTarget]:
    articles = page.locator(TIMELINE_POST)
    empty = page.get_by_text(
        re.compile(r"hasn[’']t (?:posted|shared)|no posts yet", re.I)
    )
    articles.or_(empty).first.wait_for(state="visible", timeout=timeout * 1000)

    def read_articles() -> list[tuple[str | None, list[str], str | None]]:
        return articles.evaluate_all(TIMELINE_PHOTOS, PHOTO_LINK)

    expected_handle = handle.casefold()
    seen: set[str] = set()
    for batch in scroll_batches(page, read_articles, pause_requested):
        for post_id, photos, reposter in batch:
            if post_id is None or post_id in seen:
                continue
            if reposter:
                address = urlsplit(reposter)
                if (
                    address.hostname not in X_HOSTS
                    or address.path.rstrip("/").casefold() != f"/{expected_handle}"
                ):
                    continue
            for link in photos:
                address = urlsplit(link)
                photo = POST_PATH.fullmatch(address.path)
                if (
                    address.hostname in X_HOSTS
                    and photo
                    and photo[2] == post_id
                    and photo[3] == "photo"
                    and (photo[1].casefold() == expected_handle or reposter is not None)
                ):
                    seen.add(post_id)
                    yield PostTarget(f"{ORIGIN}/{photo[1]}/status/{post_id}", True)
                    break


def post_photos(page: Page, target: PostTarget, timeout: float) -> list[str]:
    post = POST_PATH.fullmatch(urlsplit(target.url).path)
    assert post is not None
    article = (
        page.locator(MAIN_POST)
        .filter(has=page.locator('.md-download-btn[data-md-kind="post"]'))
        .first
    )
    article.wait_for(state="visible", timeout=timeout * 1000)
    if target.expects_photo:
        article.locator(f'a[href*="/status/{post[2]}/photo/"]').first.wait_for(
            state="attached", timeout=timeout * 1000
        )
    links = article.locator(PHOTO_LINK).evaluate_all(
        "links => links.map(link => link.href)"
    )
    photos: dict[str, str] = {}
    for link in links:
        address = urlsplit(link)
        photo = POST_PATH.fullmatch(address.path)
        if (
            address.hostname in X_HOSTS
            and photo
            and photo[2] == post[2]
            and photo[3] == "photo"
        ):
            photos[photo[4]] = ORIGIN + address.path.rstrip("/")
    return [photos[index] for index in sorted(photos, key=int)]


def download_photo(page: Page, url: str, timeout: float) -> str:
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    page.wait_for_url(
        lambda current: (
            urlsplit(current).hostname in X_HOSTS
            and urlsplit(current).path.casefold().rstrip("/")
            == urlsplit(url).path.casefold()
        ),
        wait_until="domcontentloaded",
        timeout=timeout * 1000,
    )
    page.locator(VIEWER_PHOTO).first.wait_for(state="visible", timeout=timeout * 1000)
    button = page.locator(VIEWER_BUTTON).first
    button.wait_for(state="visible", timeout=timeout * 1000)
    media_downloader.install_toast_observer(page)
    before = media_downloader.read_toast(page).seq
    # X's viewer backdrop can cover the injected button even though it is visible.
    button.evaluate("element => element.click()", timeout=timeout * 1000)
    toast, expected = media_downloader.wait_for_download_toast(page, before, timeout)
    if toast is None:
        raise PlaywrightTimeout(
            "Timed out waiting for Media Downloader to confirm the save."
        )
    saved, requested = media_downloader.parse_toast_counts(
        toast.text, toast.kind, expected
    )
    if toast.kind == "error" or (saved, requested) != (1, 1):
        raise RuntimeError(toast.text)
    return toast.text


def notify_discord(args: argparse.Namespace, status: str, detail: str) -> None:
    if args.setup_only or not args.webhook_url:
        return
    try:
        media_downloader.send_discord(
            args.webhook_url, f"X photo download {status}\n{args.url}\n{detail[:1400]}"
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
        print(message, flush=True)
        progress.update("Waiting", message)
    return media_downloader.sleep_interruptible(seconds, stop_check=pause_requested)


def download_posts(
    page: Page,
    posts: Iterator[PostTarget],
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    *,
    checkpoint: Checkpoint | None = None,
    photo_index: str | None = None,
    progress: RunProgress | None = None,
) -> int:
    from playwright.sync_api import Error as PlaywrightError

    progress = progress if progress is not None else RunProgress("")
    progress.update("Scanning", "Looking for unfinished posts.")
    history = checkpoint.posts if checkpoint else {}
    pacing: DownloadPacing = args.pacing
    photo_delay_due = False
    for target in posts:
        if pause_requested():
            break
        post = target.url
        post_id = post.rsplit("/", 1)[1]
        if post_id in history and history[post_id] is None:
            progress.skipped += 1
            progress.update("Scanning", "Looking for unfinished posts.")
            continue
        if progress.attempted and progress.attempted % pacing.batch_size == 0:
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
                photo_delay_due = False
        progress.attempted += 1
        print(f"Post {progress.attempted}: {post}", flush=True)
        progress.update(
            "Running", f"Opening {post}\nSign in in Chrome if X prompts you."
        )
        confirmed = set(history.get(post_id) or ())
        try:
            open_target(page, post, args.timeout, args.login_timeout)
            photos = post_photos(page, target, args.timeout)
        except SignInRequired:
            raise
        except (RuntimeError, PlaywrightError) as err:
            logging.error("Could not read photos from %s: %s", post, err)
            progress.failures += 1
            progress.record(
                f"Could not read photos from {post}: {err}".partition("\n")[0]
            )
        else:
            indexed = {photo.rsplit("/", 1)[1]: photo for photo in photos}
            if photo_index and photo_index not in indexed:
                raise RuntimeError(f"The requested photo was not found in {post}.")
            selected = (photo_index,) if photo_index else indexed
            for index in selected:
                if progress.saved == args.limit or pause_requested():
                    break
                if index in confirmed:
                    continue
                photo = indexed[index]
                if photo_delay_due:
                    seconds = media_downloader.choose_item_delay_seconds(
                        pacing.item_delay_min, pacing.item_delay_max
                    )
                    if wait_for_download_delay(
                        seconds, "before the next photo", progress, pause_requested
                    ):
                        break
                photo_delay_due = True
                progress.update(
                    "Running", f"Opening {photo}\nSign in in Chrome if X prompts you."
                )
                try:
                    open_photo(page, post, photo, args.timeout, args.login_timeout)
                    result = download_photo(page, photo, args.timeout)
                except SignInRequired:
                    raise
                except (RuntimeError, PlaywrightError) as err:
                    logging.error("%s: %s", photo, err)
                    progress.failures += 1
                    progress.record(f"Failed {photo}: {err}".partition("\n")[0])
                    continue
                confirmed.add(index)
                progress.saved += 1
                if checkpoint:
                    history[post_id] = sorted(confirmed, key=int)
                    checkpoint.save()
                print(result, flush=True)
                progress.record(result)
            if checkpoint and indexed.keys() <= confirmed:
                history[post_id] = None
                checkpoint.save()
        if (
            progress.attempted == args.max_posts
            or progress.saved == args.limit
            or pause_requested()
        ):
            break

    if pause_requested():
        print("Paused. Run the same profile URL again to continue.", flush=True)
        status = "paused"
    elif progress.failures:
        status = "finished with errors"
    else:
        status = "finished"
    summary = progress.counts()
    progress.update(status.capitalize(), summary)
    print(summary, flush=True)
    notify_discord(args, status, summary)
    return int(progress.failures > 0)


@contextmanager
def working_tab(
    context: BrowserContext, *, reuse_url: str | None = None
) -> Iterator[Page]:
    from playwright.sync_api import Error as PlaywrightError

    existing = next(
        (
            tab
            for tab in context.pages
            if reuse_url and tab.url.casefold() == reuse_url.casefold()
        ),
        None,
    )
    page = existing if existing is not None else context.new_page()
    try:
        yield page
    finally:
        try:
            if existing is None:
                page.close()
            elif (
                reuse_url is not None
                and not page.is_closed()
                and page.url != reuse_url
                and urlsplit(page.url).hostname in X_HOSTS
                and not requires_sign_in(page)
            ):
                page.goto(reuse_url, wait_until="domcontentloaded", timeout=5000)
        except PlaywrightError:
            logging.debug("Could not restore or close the working tab", exc_info=True)


def collect_posts(
    posts: Iterator[PostTarget], checkpoint: Checkpoint, max_posts: int | None
) -> list[PostTarget]:
    collected = []
    remaining = max_posts
    for post in posts:
        collected.append(post)
        if (
            remaining is not None
            and checkpoint.posts.get(post.url.rsplit("/", 1)[1], []) is not None
        ):
            remaining -= 1
            if remaining == 0:
                break
    return collected


def profile_posts(
    page: Page,
    handle: str,
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress,
) -> Iterator[PostTarget]:
    timeline_ids: set[str] = set()
    if args.include_reposts:
        progress.update(
            "Scanning profile posts",
            "Looking for original posts and reposts with photos.",
        )
        open_target(page, f"{ORIGIN}/{handle}", args.timeout, args.login_timeout)
        page.evaluate("window.scrollTo(0, 0)")
        for post in timeline_posts(page, handle, args.timeout, pause_requested):
            timeline_ids.add(post.url.rsplit("/", 1)[1])
            yield post

    if pause_requested():
        return
    progress.update("Opening Photos grid", "Sign in in Chrome if X prompts you.")
    open_target(page, args.url, args.timeout, args.login_timeout)
    page.evaluate("window.scrollTo(0, 0)")
    for post in grid_posts(page, handle, args.timeout, pause_requested):
        if post.url.rsplit("/", 1)[1] not in timeline_ids:
            yield post


def run(
    args: argparse.Namespace,
    pause_requested: Callable[[], bool],
    progress: RunProgress | None = None,
) -> int:
    from playwright.sync_api import sync_playwright

    target = args.url
    progress = progress if progress is not None else RunProgress(target)
    progress.update("Starting", "Connecting to visible Chrome.")
    if not (args.extension_dir / "manifest.json").is_file():
        raise RuntimeError(f"No unpacked extension manifest at {args.extension_dir}.")

    endpoint, _ = media_downloader.ensure_chrome(
        args.chrome_bin, args.profile_dir, "127.0.0.1", args.cdp_port
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(
            endpoint, is_local=True, timeout=10000
        )
        cdp = media_downloader.restore_default_download_behavior(browser)
        extension_path = str(args.extension_dir.resolve())
        extensions = cdp.send("Extensions.getExtensions")["extensions"]
        loaded = next(
            (
                item
                for item in extensions
                if item.get("path") == extension_path and item.get("enabled")
            ),
            None,
        )
        if loaded is None:
            loaded = cdp.send("Extensions.loadUnpacked", {"path": extension_path})
        print(
            f"Media Downloader loaded ({loaded['id']}) in visible Chrome at {endpoint}.",
            flush=True,
        )
        context = browser.contexts[0]
        if args.setup_only:
            open_target(context.new_page(), target, args.timeout)
            progress.update("Ready", "Chrome is open. Sign in to X if prompted.")
            return 0

        post_match = POST_PATH.fullmatch(urlsplit(target).path)
        if post_match:
            post = PostTarget(
                f"{ORIGIN}/{post_match[1]}/status/{post_match[2]}",
                post_match[4] is not None,
            )
            with working_tab(context) as page:
                return download_posts(
                    page,
                    iter((post,)),
                    args,
                    pause_requested,
                    photo_index=post_match[4],
                    progress=progress,
                )

        profile = PROFILE_PATH.fullmatch(urlsplit(target).path)
        assert profile is not None
        handle = profile[1]
        with (
            profile_checkpoint(args.state_dir, handle, fresh=args.fresh) as checkpoint,
            working_tab(context, reuse_url=target if args.single_tab else None) as grid,
        ):
            print(f"Profile progress: {checkpoint.path}", flush=True)
            posts = profile_posts(grid, handle, args, pause_requested, progress)
            if args.single_tab:
                print(
                    "Scanning the profile before downloading in the same tab.",
                    flush=True,
                )
                progress.update("Scanning", "Collecting post links before downloading.")
                collected = collect_posts(posts, checkpoint, args.max_posts)
                return download_posts(
                    grid,
                    iter(collected),
                    args,
                    pause_requested,
                    checkpoint=checkpoint,
                    progress=progress,
                )
            with working_tab(context) as reader:
                return download_posts(
                    reader,
                    posts,
                    args,
                    pause_requested,
                    checkpoint=checkpoint,
                    progress=progress,
                )


def main(argv: list[str] | None = None) -> int:
    media_downloader.load_dotenv(media_downloader.DEFAULT_ENV_FILE)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url", default=os.getenv("X_URL"), help="X profile, post, or photo URL"
    )
    parser.add_argument("--limit", type=int, help="maximum number of photos to save")
    parser.add_argument(
        "--include-reposts",
        action="store_true",
        help="include reposted photos from the account's Posts tab",
    )
    parser.add_argument(
        "--single-tab",
        action="store_true",
        help="scan and download profile photos in the same Chrome tab",
    )
    parser.add_argument(
        "--max-posts",
        type=int,
        help="maximum number of unfinished posts to attempt this run",
    )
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
        default=os.getenv("EXTENSION_DIR") or DEFAULT_EXTENSION,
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
    args.extension_dir = args.extension_dir.expanduser()
    args.state_dir = args.state_dir.expanduser()

    from playwright.sync_api import Error as PlaywrightError

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    progress = RunProgress(
        args.url, args.summary_file.expanduser() if args.summary_file else None
    )
    paused = False

    def request_pause(_signum: int, _frame: object) -> None:
        nonlocal paused
        if paused:
            raise KeyboardInterrupt
        paused = True
        os.write(
            2, b"Pause requested. Finishing the current photo if one is in progress.\n"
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
