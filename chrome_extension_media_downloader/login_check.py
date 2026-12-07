# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.64.1"]
# ///
"""Open a configured Chrome profile for manual setup or a site sign-in check."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

if __package__:
    from . import extension_settings, ig_posts_auto, twitter_posts_auto
else:
    import extension_settings
    import ig_posts_auto
    import twitter_posts_auto

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Page


@dataclass(frozen=True)
class LoginSite:
    name: str
    home: str
    hosts: tuple[str, ...]
    login_paths: tuple[str, ...]
    signed_in_controls: str


SITES = {
    "ig": LoginSite(
        "Instagram",
        "https://www.instagram.com/",
        ("www.instagram.com", "instagram.com"),
        ("/accounts/login", "/challenge", "/checkpoint"),
        'a[href="/direct/inbox/"], a[href="/direct/inbox"], a[href="/accounts/edit/"]',
    ),
    "x": LoginSite(
        "X",
        "https://x.com/home",
        tuple(twitter_posts_auto.X_HOSTS),
        ("/login", "/i/flow/login", "/i/jf/onboarding", "/account/access"),
        'a[href="/compose/post"], [data-testid="AppTabBar_Profile_Link"], '
        '[data-testid="SideNav_NewTweet_Button"]',
    ),
}


def launch_browser(site: str, env_file: Path, *, reload_extension: bool = False) -> int:
    return launch_profile_helper(
        site, env_file, "--launch-browser", reload_extension=reload_extension
    )


def launch_login_check(
    site: str, env_file: Path, *, reload_extension: bool = False
) -> int:
    return launch_profile_helper(site, env_file, reload_extension=reload_extension)


def launch_profile_helper(
    site: str, env_file: Path, *options: str, reload_extension: bool = False
) -> int:
    try:
        return subprocess.run(
            [
                "uv",
                "run",
                str(Path(__file__).resolve()),
                site,
                "--env-file",
                str(env_file),
                *options,
                *(["--reload-chrome-extension"] if reload_extension else []),
            ],
            check=False,
        ).returncode
    except OSError as err:
        logging.error("Could not start the Chrome profile helper: %s", err)
        return 1
    except KeyboardInterrupt:
        return 130


def chrome_settings(site: str, env_file: Path) -> tuple[Path, int]:
    ig_posts_auto.load_dotenv(env_file)
    shared_profile = os.getenv("CHROME_PROFILE_DIR", "").strip()
    if site == "ig":
        profile = os.getenv("IG_CHROME_PROFILE_DIR", "").strip() or shared_profile
        return Path(
            profile or ig_posts_auto.DEFAULT_PROFILE_DIR
        ).expanduser(), ig_posts_auto.resolve_cdp_port(None)

    profile = os.getenv("X_CHROME_PROFILE_DIR", "").strip() or shared_profile
    raw_port = os.getenv("X_CDP_PORT", "").strip()
    try:
        port = int(raw_port) if raw_port else twitter_posts_auto.DEFAULT_PORT
    except ValueError as err:
        raise ValueError("X_CDP_PORT must be an integer.") from err
    if not 1 <= port <= 65535:
        raise ValueError("X_CDP_PORT must be between 1 and 65535.")
    return Path(profile or twitter_posts_auto.DEFAULT_PROFILE).expanduser(), port


def prepare_profile_extension(
    browser: Browser, *, reload_extension: bool = False
) -> None:
    directory = extension_settings.extension_directory(
        default=twitter_posts_auto.DEFAULT_EXTENSION
    )
    ready, message = extension_settings.verify_media_downloader_extension(
        browser.contexts[0], directory, reload_extension=reload_extension
    )
    if not ready:
        raise RuntimeError(message)
    print(message, flush=True)


def wait_for_browser_exit(endpoint: str) -> None:
    while True:
        try:
            with urlopen(f"{endpoint}/json/list", timeout=5) as response:
                targets = json.load(response)
        except URLError as err:
            if isinstance(err.reason, (ConnectionRefusedError, ConnectionResetError)):
                return
            raise
        except (ConnectionRefusedError, ConnectionResetError):
            return
        # Extensions can keep Chrome running after the last window closes.
        if not any(target.get("type") == "page" for target in targets):
            return
        time.sleep(0.5)


def has_signed_in_controls(page: Page, site: LoginSite) -> bool:
    url = urlsplit(page.url)
    return (
        url.scheme == "https"
        and url.hostname in site.hosts
        and not url.path.startswith(site.login_paths)
        and page.locator(site.signed_in_controls)
        .filter(visible=True)
        .first.is_visible()
    )


def wait_for_login(page: Page, site: LoginSite, timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while not page.is_closed() and time.monotonic() < deadline:
        if has_signed_in_controls(page, site):
            return
        page.wait_for_timeout(500)
    raise RuntimeError(f"Could not confirm {site.name} sign-in in the check tab.")


def open_profile(
    site: LoginSite,
    profile: Path,
    port: int,
    login_timeout: int | None,
    *,
    reload_extension: bool = False,
) -> None:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    endpoint, launched = ig_posts_auto.ensure_chrome(
        "google-chrome", profile, "127.0.0.1", port
    )
    manual_window_open = False
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(
                endpoint, is_local=True, timeout=10000
            )
            page = None
            try:
                # Keep Chrome's normal download destination during manual browsing.
                ig_posts_auto.restore_default_download_behavior(browser)
                prepare_profile_extension(browser, reload_extension=reload_extension)
                page = browser.contexts[0].new_page()
                page.bring_to_front()
                if login_timeout is None:
                    page.goto("chrome://settings/", wait_until="domcontentloaded")
                    print(
                        f"Opened {site.name} Chrome settings. Close the last window for this profile to exit.",
                        flush=True,
                    )
                    manual_window_open = True
                else:
                    print(
                        f"Checking {site.name}. Sign in in Chrome if prompted.",
                        flush=True,
                    )
                    page.goto(site.home, wait_until="domcontentloaded", timeout=30000)
                    wait_for_login(page, site, login_timeout)
                    print(f"Signed in to {site.name}.", flush=True)
            finally:
                with suppress(PlaywrightError):
                    if launched is not None and not manual_window_open:
                        browser.new_browser_cdp_session().send("Browser.close")
                    elif page is not None and not manual_window_open:
                        page.close()
    finally:
        if launched is not None and not manual_window_open:
            try:
                launched.wait(timeout=3)
            except subprocess.TimeoutExpired:
                ig_posts_auto.close_launched_chrome(launched)

    if manual_window_open:
        wait_for_browser_exit(endpoint)


def main(argv: list[str] | None = None) -> int:
    from playwright.sync_api import Error as PlaywrightError

    parser = argparse.ArgumentParser(description=__doc__)
    extension_settings.add_reload_argument(parser)
    parser.add_argument("site", choices=SITES)
    parser.add_argument(
        "--launch-browser",
        action="store_true",
        help="open Chrome settings for manual setup",
    )
    parser.add_argument("--env-file", type=Path, default=ig_posts_auto.DEFAULT_ENV_FILE)
    parser.add_argument(
        "--timeout", type=int, default=300, help="seconds to wait for sign-in"
    )
    args = parser.parse_args(argv)
    if args.timeout < 1:
        parser.error("--timeout must be at least 1 second")
    try:
        profile, port = chrome_settings(args.site, args.env_file.expanduser())
        open_profile(
            SITES[args.site],
            profile,
            port,
            None if args.launch_browser else args.timeout,
            reload_extension=args.reload_chrome_extension,
        )
    except (OSError, PlaywrightError, RuntimeError, ValueError) as err:
        logging.error("%s", err)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
