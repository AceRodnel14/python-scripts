"""Verify Media Downloader and configure its date preferences before a run."""

from __future__ import annotations

import argparse
import os
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page


def add_reload_argument(
    parser: argparse.ArgumentParser | argparse._MutuallyExclusiveGroup,
) -> None:
    parser.add_argument(
        "--reload-chrome-extension",
        action="store_true",
        help="reload Media Downloader from disk before checking its required date settings",
    )


def extension_directory(
    override: Path | None = None, default: Path | None = None
) -> Path | None:
    configured = override or os.environ.get("EXTENSION_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    if default and (default / "manifest.json").is_file():
        return default
    return None


def find_media_downloader(
    extensions: list[dict[str, Any]],
) -> tuple[str | None, str]:
    """Verify Media Downloader is present and enabled in chrome://extensions entries."""
    disabled_match: dict[str, Any] | None = None
    for item in extensions:
        name = str(item.get("name", ""))
        lower_name = name.lower()
        if "media downloader" not in lower_name and "mediadownloader" not in lower_name:
            continue
        state = str(item.get("state", "")).upper()
        ext_id = str(item.get("id", "?"))
        if state == "ENABLED":
            return (
                ext_id,
                f"Verified Media Downloader extension is enabled ({name}, id={ext_id}).",
            )
        disabled_match = {"name": name, "id": ext_id, "state": state or "UNKNOWN"}

    if disabled_match is not None:
        return (
            None,
            (
                f"Media Downloader extension ({disabled_match['name']}, id={disabled_match['id']}) "
                f"is installed but not enabled (state={disabled_match['state']}). "
                "Enable it in chrome://extensions and retry."
            ),
        )
    return (
        None,
        (
            "Media Downloader Chrome extension is not installed or loaded in this Chrome profile. "
            "Install it in chrome://extensions (Load unpacked) or set EXTENSION_DIR in .env, then retry."
        ),
    )


def check_media_downloader_extension_entries(
    extensions: list[dict[str, Any]],
) -> tuple[bool, str]:
    extension_id, message = find_media_downloader(extensions)
    return extension_id is not None, message


def installed_extensions(page: Page) -> list[dict[str, Any]]:
    page.goto("chrome://extensions", wait_until="domcontentloaded", timeout=10000)
    items = page.evaluate(
        """async () => {
            if (!globalThis.chrome?.developerPrivate?.getExtensionsInfo) {
                return null;
            }
            const res = chrome.developerPrivate.getExtensionsInfo();
            const list = res && typeof res.then === "function"
                ? await res
                : await new Promise((resolve) =>
                    chrome.developerPrivate.getExtensionsInfo(resolve)
                  );
            return (list || []).map((x) => ({
                id: String(x.id || ""),
                name: String(x.name || ""),
                state: String(x.state || ""),
                path: String(x.path || ""),
            }));
        }"""
    )
    if items is None:
        raise RuntimeError(
            "Could not query installed extensions via chrome://extensions."
        )
    return items


def ensure_unpacked_extension(
    page: Page, directory: Path | None, *, reload_extension: bool = False
) -> str:
    entries = installed_extensions(page)
    if directory is None:
        extension_id, message = find_media_downloader(entries)
        if not extension_id:
            raise RuntimeError(message)
        if not reload_extension:
            return extension_id
        path = next(e["path"] for e in entries if e["id"] == extension_id)
        if not path:
            raise RuntimeError(
                "Set EXTENSION_DIR to the unpacked Media Downloader folder to reload it."
            )
        directory = Path(path)
    directory = directory.resolve()
    if not reload_extension:
        for entry in entries:
            if entry["path"] == str(directory) and entry["state"] == "ENABLED":
                return entry["id"]
    if not (directory / "manifest.json").is_file():
        raise RuntimeError(
            f"No unpacked Media Downloader manifest in {directory}. Check EXTENSION_DIR."
        )
    cdp = page.context.browser.new_browser_cdp_session()
    try:
        return cdp.send("Extensions.loadUnpacked", {"path": str(directory)})["id"]
    finally:
        cdp.detach()


def configure_dates(page: Page, extension_id: str) -> str:
    page.goto(
        f"chrome-extension://{extension_id}/options.html",
        wait_until="domcontentloaded",
        timeout=10000,
    )
    settings = page.evaluate("() => MDSettings.load()")
    directory = os.getenv("EXIFTOOL_DIR", "").strip() or settings.get("exiftoolDir", "")
    if not directory or not Path(directory).is_absolute():
        raise RuntimeError(
            "Set EXIFTOOL_DIR to the absolute folder containing ExifTool in .env."
        )

    desired = {
        "exiftoolDir": directory,
        "exiftoolEnabled": True,
        "preferDescriptionDate": True,
    }
    if not desired.keys() <= settings.keys():
        raise RuntimeError(
            "Update Media Downloader to a version with ExifTool and description YYMMDD settings."
        )

    result = page.evaluate(
        """async dir => {
            let timer;
            try {
                return await Promise.race([
                    chrome.runtime.sendMessage({type: "exiftoolTest", exiftoolDir: dir}),
                    new Promise(resolve => {
                        timer = setTimeout(() => resolve({ok: false, error:
                            "The native helper did not reply within 15 seconds."}), 15000);
                    }),
                ]);
            } finally {
                clearTimeout(timer);
            }
        }""",
        directory,
    )
    if not result or not result.get("ok"):
        reason = (result or {}).get("error") or "No response from the native helper."
        raise RuntimeError(f"ExifTool test failed for {directory}: {reason}")

    if any(settings[key] != value for key, value in desired.items()):
        page.evaluate("patch => MDSettings.save(patch)", desired)
        saved = page.evaluate("() => MDSettings.load()")
        if any(saved.get(key) != value for key, value in desired.items()):
            raise RuntimeError("Media Downloader did not retain its date preferences.")
    return f"Verified Media Downloader ({extension_id}): ExifTool {result['version']} in {directory}, description YYMMDD enabled."


def verify_media_downloader_extension(
    context: BrowserContext,
    directory: Path | None = None,
    *,
    reload_extension: bool = False,
) -> tuple[bool, str]:
    from playwright.sync_api import Error as PlaywrightError

    page = None
    try:
        page = context.new_page()
        extension_id = ensure_unpacked_extension(
            page, directory, reload_extension=reload_extension
        )
        return True, configure_dates(page, extension_id)
    except (PlaywrightError, OSError, RuntimeError) as err:
        return False, f"Media Downloader setup failed: {err}"
    finally:
        if page is not None:
            with suppress(PlaywrightError):
                page.close()
