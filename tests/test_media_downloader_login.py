from pathlib import Path
from unittest.mock import MagicMock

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
