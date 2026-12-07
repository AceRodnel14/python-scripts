import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.error import URLError

import pytest

from chrome_extension_media_downloader import (
    extension_settings,
    ig_auto,
    login_check,
    twitter_auto,
)


def test_login_flags_select_the_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = MagicMock(return_value=0)
    monkeypatch.setattr(ig_auto, "launch_login_check", launch)
    monkeypatch.setattr(twitter_auto, "launch_login_check", launch)
    env_file = tmp_path / ".env"

    assert ig_auto.main(["--login", "--env-file", str(env_file)]) == 0
    launch.assert_called_once_with("ig", env_file, reload_extension=False)
    launch.reset_mock()

    assert twitter_auto.main(["--login"]) == 0
    launch.assert_called_once_with(
        "x", ig_auto.DEFAULT_ENV_FILE, reload_extension=False
    )


def test_launch_browser_flags_bypass_tuis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = MagicMock(return_value=1)
    monkeypatch.setattr(ig_auto, "launch_browser", launch)
    monkeypatch.setattr(twitter_auto, "launch_browser", launch)
    env_file = tmp_path / ".env"

    assert ig_auto.main(["--launch-browser", "--env-file", str(env_file)]) == 1
    launch.assert_called_once_with("ig", env_file, reload_extension=False)
    launch.reset_mock()
    assert twitter_auto.main(["--launch-browser"]) == 1
    launch.assert_called_once_with(
        "x", ig_auto.DEFAULT_ENV_FILE, reload_extension=False
    )


@pytest.mark.parametrize(
    "last_response",
    [b'[{"type":"service_worker"}]', URLError(ConnectionRefusedError())],
)
def test_launch_browser_waits_for_last_window(
    last_response: bytes | URLError, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoint = "http://127.0.0.1:9345"
    request = MagicMock(
        side_effect=[
            BytesIO(b'[{"type":"page"},{"type":"page"}]'),
            BytesIO(b'[{"type":"page"}]'),
            BytesIO(last_response)
            if isinstance(last_response, bytes)
            else last_response,
        ]
    )
    monkeypatch.setattr(login_check, "urlopen", request)
    monkeypatch.setattr(login_check.time, "sleep", lambda _: None)

    login_check.wait_for_browser_exit(endpoint)
    assert [call.args[0] for call in request.call_args_list] == [
        f"{endpoint}/json/list"
    ] * 3


@pytest.mark.parametrize("site", ["ig", "x"])
def test_login_prepares_extension_before_navigation(site, tmp_path, monkeypatch):
    calls = MagicMock()
    browser = MagicMock()
    page = browser.contexts[0].new_page.return_value
    playwright = MagicMock()
    playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value = browser
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(Error=RuntimeError, sync_playwright=playwright),
    )
    monkeypatch.setattr(
        login_check.ig_posts_auto, "ensure_chrome", lambda *args: ("local", None)
    )
    monkeypatch.setattr(login_check, "prepare_profile_extension", calls.prepare)
    monkeypatch.setattr(login_check, "wait_for_login", calls.signed_in)
    page.goto.side_effect = calls.navigate

    config = login_check.SITES[site]
    login_check.open_profile(config, tmp_path, 9222, 30)

    assert [call[0] for call in calls.mock_calls] == [
        "prepare",
        "navigate",
        "signed_in",
    ]
    calls.prepare.assert_called_once_with(browser, reload_extension=False)
    calls.signed_in.assert_called_once_with(page, config, 30)
    page.close.assert_called_once()


def test_extension_install_reuse_and_forced_reload(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text("{}")
    page = MagicMock()
    cdp = page.context.browser.new_browser_cdp_session.return_value
    cdp.send.return_value = {"id": "media-downloader"}
    enabled = {
        "id": "media-downloader",
        "path": str(tmp_path),
        "state": "ENABLED",
        "name": "Media Downloader",
    }
    page.evaluate.side_effect = [[], [enabled], [enabled], [enabled]]
    install = extension_settings.ensure_unpacked_extension
    assert install(page, tmp_path) == enabled["id"]
    cdp.send.assert_called_once_with("Extensions.loadUnpacked", {"path": str(tmp_path)})
    cdp.send.reset_mock()
    assert install(page, tmp_path) == enabled["id"]
    cdp.send.assert_not_called()
    assert install(page, tmp_path, reload_extension=True) == enabled["id"]
    cdp.send.assert_called_once_with("Extensions.loadUnpacked", {"path": str(tmp_path)})
    cdp.send.reset_mock()
    assert install(page, None, reload_extension=True) == enabled["id"]
    cdp.send.assert_called_once_with("Extensions.loadUnpacked", {"path": str(tmp_path)})


@pytest.mark.parametrize("launcher,site", [(ig_auto, "ig"), (twitter_auto, "x")])
@pytest.mark.parametrize(
    "flag,helper",
    [("--login", "launch_login_check"), ("--launch-browser", "launch_browser")],
)
def test_reload_modifier_reaches_both_setup_modes(
    launcher, site, flag, helper, monkeypatch
):
    run = MagicMock(return_value=0)
    monkeypatch.setattr(launcher, helper, run)
    assert launcher.main([flag, "--reload-chrome-extension"]) == 0
    run.assert_called_once_with(site, ig_auto.DEFAULT_ENV_FILE, reload_extension=True)


@pytest.mark.parametrize(
    ("site", "logged_out", "signed_in"),
    [
        (
            "ig",
            "https://www.instagram.com/accounts/login/",
            "https://www.instagram.com/",
        ),
        ("x", "https://x.com/i/jf/onboarding/web", "https://x.com/home"),
    ],
)
def test_browser_check_requires_sign_in_controls_on_the_site(
    site: str, logged_out: str, signed_in: str
) -> None:
    page = MagicMock(url=logged_out)
    page.is_closed.return_value = False
    signed_in_control = page.locator.return_value.filter.return_value.first
    signed_in_control.is_visible.return_value = True
    config = login_check.SITES[site]

    assert not login_check.has_signed_in_controls(page, config)
    page.url = "https://accounts.google.com/"
    assert not login_check.has_signed_in_controls(page, config)

    page.url = signed_in
    signed_in_control.is_visible.return_value = False

    def complete_login(_delay: int) -> None:
        signed_in_control.is_visible.return_value = True

    page.wait_for_timeout.side_effect = complete_login
    login_check.wait_for_login(page, config, 5)
    page.wait_for_timeout.assert_called_once_with(500)
