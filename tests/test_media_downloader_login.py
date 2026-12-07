from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock
from urllib.error import URLError

import pytest

from chrome_extension_media_downloader import ig_auto, login_check, twitter_auto


def test_login_flags_select_the_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = MagicMock(return_value=0)
    monkeypatch.setattr(ig_auto, "launch_login_check", launch)
    monkeypatch.setattr(twitter_auto, "launch_login_check", launch)
    env_file = tmp_path / ".env"

    assert ig_auto.main(["--login", "--env-file", str(env_file)]) == 0
    launch.assert_called_once_with("ig", env_file)
    launch.reset_mock()

    assert twitter_auto.main(["--login"]) == 0
    launch.assert_called_once_with("x", ig_auto.DEFAULT_ENV_FILE)


def test_launch_browser_flags_bypass_tuis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launch = MagicMock(return_value=1)
    monkeypatch.setattr(ig_auto, "launch_browser", launch)
    monkeypatch.setattr(twitter_auto, "launch_browser", launch)
    env_file = tmp_path / ".env"

    assert ig_auto.main(["--launch-browser", "--env-file", str(env_file)]) == 1
    launch.assert_called_once_with("ig", env_file)
    launch.reset_mock()
    assert twitter_auto.main(["--launch-browser"]) == 1
    launch.assert_called_once_with("x", ig_auto.DEFAULT_ENV_FILE)


@pytest.mark.parametrize(
    "last_response",
    [b'[{"type":"service_worker"}]', URLError(ConnectionRefusedError())],
)
def test_launch_browser_waits_for_last_window(
    last_response: bytes | URLError, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = tmp_path / "profile"
    monkeypatch.setenv("X_CHROME_PROFILE_DIR", str(profile))
    monkeypatch.setenv("X_CDP_PORT", "9345")
    endpoint = "http://127.0.0.1:9345"
    ensure = MagicMock(return_value=(endpoint, None))
    monkeypatch.setattr(login_check.ig_posts_auto, "ensure_chrome", ensure)
    request = MagicMock(
        side_effect=[
            nullcontext(),
            BytesIO(b'[{"type":"page"},{"type":"page"}]'),
            BytesIO(b'[{"type":"page"}]'),
            BytesIO(last_response)
            if isinstance(last_response, bytes)
            else last_response,
        ]
    )
    monkeypatch.setattr(login_check, "urlopen", request)
    monkeypatch.setattr(login_check.time, "sleep", lambda _: None)

    assert login_check.launch_browser("x", tmp_path / ".env") == 0
    ensure.assert_called_once_with("google-chrome", profile, "127.0.0.1", 9345)
    setup = request.call_args_list[0].args[0]
    assert (setup.get_method(), setup.full_url) == (
        "PUT",
        f"{endpoint}/json/new?chrome://settings/",
    )
    assert [call.args[0] for call in request.call_args_list[1:]] == [
        f"{endpoint}/json/list"
    ] * 3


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
