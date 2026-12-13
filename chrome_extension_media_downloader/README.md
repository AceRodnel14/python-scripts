# Instagram Auto-Downloaders (Media Downloader Chrome Extension)

Playwright automation scripts for Linux / WSL that drive the **Media Downloader** Chrome extension in a visible Chrome window:

- **`ig_auto.py`** *(interactive TUI launcher)* — Prompts for a URL (pre-filled from `.env`), detects which script applies (asking you to pick Posts / Reels / Highlights / Stories for a profile URL), lets you choose **Verbose** (50/50 vertical split of live `.log` + live `_summary.txt`) or **Silent** (full-width live `_summary.txt`), and runs the chosen script.
- **`ig_select.py`** *(standalone selective TUI)* — Opens a profile in visible Chrome (editable CDP port, default `9225`) with **`+`** / **`✓`** tile selectors, or lets you paste newline-separated post/reel URLs in a **Manual Add** box. Stores selections and per-item download status in a git-ignored JSON file under `chrome_extension_media_downloader/lists/<name>.json`, and downloads pending items in the **same Chrome window** in batches of 5 (`5–30s` between items, `5–10m` between batches).
- **`ig_select_auto.py`** — Playwright CLI worker behind `ig_select.py` (supports `--mode select-and-download`, `--mode select`, and `--mode download`).
- **`ig_stories_auto.py`** — Downloads available Instagram stories (from the home tray, a user profile, or a direct `/stories/...` URL), pausing/resuming each slide until `"Date set."` appears.
- **`ig_posts_auto.py`** — Downloads all posts/media on an Instagram profile (`https://www.instagram.com/<user>/`) or Saved collection (`https://www.instagram.com/<user>/saved/all-posts/` or `/<user>/saved/<collection>/<id>/`) row-by-row (or by configurable `--batch-size`), waiting a randomized 5–30 second delay between posts and a randomized 5–10 whole-minute delay between rows/batches until the last row finishes.
- **`ig_reels_auto.py`** — Downloads all reels on an Instagram profile's Reels tab row-by-row (accepts either `https://www.instagram.com/<user>/`—automatically appending `/reels/`—or `https://www.instagram.com/<user>/reels/`) with the same randomized 5–30s per-reel and 5–10m per-row delays.
- **`ig_highlights_auto.py`** — Downloads all highlights on an Instagram profile (`https://www.instagram.com/<user>/`, dynamically discovering all highlights via the carousel) or a single highlight (`https://www.instagram.com/stories/highlights/<id>/`), pausing/resuming each slide until `"Date set."` appears.

All Instagram scripts share the same `.env` file (`IG_URL`, `IG_DISCORD_WEBHOOK_URL`, `IG_CHROME_PROFILE_DIR`, `IG_CDP_PORT`, plus legacy unprefixed fallbacks), verify that the **Media Downloader** extension is installed and enabled in Chrome before navigating to Instagram (exiting immediately if missing or disabled), overwrite their own `.log` and `_summary.txt` files each run (updated atomically after every download), and send optional Discord webhook notifications on completion, warnings, media-count mismatches, download failures, stuck downloads, login redirects, or page/network errors.

## Open Chrome for manual setup

From the repository root, run the command for the profile you want to configure.

```bash
uv run chrome_extension_media_downloader/ig_auto.py --launch-browser
uv run chrome_extension_media_downloader/twitter_auto.py --launch-browser
```

Both `--launch-browser` and `--login` load Media Downloader from `EXTENSION_DIR` when needed, reuse an enabled copy from the same folder, and check the ExifTool and YYMMDD settings. If ExifTool or the YYMMDD preference cannot be verified, the command stops before opening the settings or sign-in page. The launcher opens Chrome settings in the site's configured profile, reusing its running browser if available. You can change settings, manage extensions, or sign in manually. Close the last window for that profile to return to the terminal.

### Reload after updating the extension folder

`EXTENSION_DIR` points to the **media-downloader** folder containing `manifest.json`. Instagram and X install it from that folder if needed. Each run tests ExifTool, enables date writing and **Prefer description YYMMDD date** if needed, and continues once both settings are verified.

Use `--reload-chrome-extension` to force Chrome to read the current files in that folder, including after editing the extension or updating its checkout. The extension keeps its saved preferences. For example:

```bash
uv run chrome_extension_media_downloader/ig_auto.py --launch-browser --reload-chrome-extension
uv run chrome_extension_media_downloader/twitter_auto.py --login --reload-chrome-extension
```

## Check your Chrome sign-in

```bash
uv run chrome_extension_media_downloader/ig_auto.py --login
uv run chrome_extension_media_downloader/twitter_auto.py --login
```

Each command uses that site's Chrome profile and debugging port from `.env`. If the site prompts you, sign in in visible Chrome. The command verifies the signed-in page and exits. It closes the tab it opened in an existing browser, or closes the Chrome instance it started. The check waits up to five minutes for sign-in.

---

## Prerequisites & Setup (Linux / WSL)

### 1. Install `uv` (and Python)

`uv` reads the inline `# /// script` header in each script, automatically downloads Python 3.11+ if needed, and installs `playwright==1.64.1` in an isolated cache—no manual virtualenv or `pip install` required.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Restart your shell (or `source ~/.local/bin/env`), then verify:

```bash
uv --version
```

### 2. Google Chrome, Instagram Login & Media Downloader

All scripts drive a visible **Google Chrome** instance (`google-chrome`, via WSLg or a Linux desktop display) with a dedicated profile directory (`~/.mediadownloader-chrome-profile`) so your everyday browser stays separate.

1. Make sure `google-chrome` is installed and on `PATH`.
2. First-time profile setup (skip if already done):
   - Launch Chrome with that profile (or run a script once—if Instagram redirects to login, log in manually in that window).
   - To keep Media Downloader installed even when opening Chrome directly, visit `chrome://extensions`, enable **Developer mode**, choose **Load unpacked**, and select the folder containing the extension's `manifest.json`. Do this once per profile and keep the folder at the same absolute path as `EXTENSION_DIR`. The scripted session load alone lasts until Chrome exits.
   - Register the extension's native helper once for each Chrome profile. From the unpacked extension folder, run `./native/install.sh --profile-dir "/absolute/path/to/chrome-profile"` for the Instagram and X profile directories you use. Restart those browsers if they were open.

> **Note:** If Chrome is already open with the same `--profile-dir` *without* `--remote-debugging-port=9222`, close it first so the script can launch it with CDP enabled.

### 3. Configure `.env`

Copy `.env.sample` to `.env` in this folder:

```bash
cp chrome_extension_media_downloader/.env.sample chrome_extension_media_downloader/.env
```

Edit `.env`:

```dotenv
IG_URL=
IG_DISCORD_WEBHOOK_URL=
IG_CHROME_PROFILE_DIR=~/.mediadownloader-chrome-profile
IG_CDP_PORT=9225
EXTENSION_DIR=
EXIFTOOL_DIR=/absolute/path/to/folder-containing-exiftool
```

Instagram and X download runs enable **Write the post date into downloaded photos and videos with exiftool** and **Prefer description YYMMDD date**. Set `EXIFTOOL_DIR` once for both sites, or leave it empty to use each profile's saved ExifTool folder. Before downloading, each worker runs the extension's **Test** action and checks the saved preferences. A failed check stops the run with the helper's error. Other settings keep their existing values or the extension defaults.

When an Instagram caption or X post contains exactly one valid YYMMDD date, the extension uses it for filenames and media timestamps. Otherwise it uses the post time.

CLI flags (`--url`, `--webhook-url`, `--profile-dir`, `--cdp-port`) always take precedence over `.env`. Legacy unprefixed keys (`URL`, `DISCORD_WEBHOOK_URL`, `CHROME_PROFILE_DIR`, `CDP_PORT`) are still supported as fallbacks.

---

## Running `ig_auto.py` (Interactive TUI)

```bash
uv run chrome_extension_media_downloader/ig_auto.py

# Or pre-fill a URL
uv run chrome_extension_media_downloader/ig_auto.py --url https://www.instagram.com/<user>/
```

- **Default URL**: when `URL` is unset, the input starts empty with `https://instagram.com` as the placeholder/default — press **Start** immediately to run `ig_stories_auto.py` on Instagram Home, or press `Ctrl+V` directly to paste any Instagram URL without clearing the field first.
- **Verbose mode**: passes `--verbose` to the child script and splits the terminal 50/50 vertically — live `.log` on the left, live `_summary.txt` on the right.
- **Silent mode**: shows a single full-width live view of `_summary.txt`.
- **Copy to Clipboard**: both live panes include a **Copy Log to Clipboard** / **Copy Summary to Clipboard** button at the top for quick troubleshooting.
- **Download pacing (Posts / Reels)**: open the collapsible **Download pacing** section (or pass `--batch-size`, `--item-delay-min`, `--item-delay-max`, `--delay-min`, `--delay-max` on the CLI) to override items per batch (leave blank to batch by visual grid row), download delay in seconds (default `5–30`), and batch delay in minutes (default `5–10`). When changed in the launcher and you click **Start**, the updated values are saved to `.env` (`IG_BATCH_SIZE`, `IG_ITEM_DELAY_MIN`, `IG_ITEM_DELAY_MAX`, `IG_DELAY_MIN`, `IG_DELAY_MAX`) and automatically loaded on future runs (including direct CLI runs of `ig_posts_auto.py` and `ig_reels_auto.py`, where CLI flags still override `.env`).
- For Posts and Reels, choose **Scan as you go** to download each visible row before scrolling. If a grid button is unavailable, the worker opens the permalink in one reusable detail tab and leaves the grid at its current scroll position. **Full scan first** collects the links from the selected grid, unloads the grid, then opens each unfinished permalink to download it. Both launchers and their profile workers accept `--scan-mode as-you-go` (default) or `--scan-mode full-first`.
- **Pause & Resume (Posts / Reels)**: press `p` (or click **Pause after row**) to finish the current row, save a per-profile checkpoint under `.state/`, and stop cleanly. Re-entering the same URL shows the saved checkpoint and resumes automatically (downloading any new posts at the top, retrying prior failures, and skipping already-downloaded items even if rows shifted); check **Start fresh** to clear and restart.
- Shortcuts: `p` pauses Posts/Reels after the current row (`SIGUSR1`), `s` stops the running script cleanly (`SIGINT`, flushing `Status: interrupted`), `r` starts a new run once finished, `q` quits.

---

## Running `ig_stories_auto.py`

```bash
# Dry run
uv run chrome_extension_media_downloader/ig_stories_auto.py --dry-run

# Real run (home story tray, or URL from .env)
uv run chrome_extension_media_downloader/ig_stories_auto.py

# Specific user's stories (overrides URL)
uv run chrome_extension_media_downloader/ig_stories_auto.py --url https://www.instagram.com/<user>/
```

Key flags: `--url`, `--webhook-url`, `--profile-dir`, `--include-seen`, `--dry-run`, `--stuck-timeout` (default `300`s), `--log-file` (default `ig_stories_auto.log`), `--summary-file` (default `ig_stories_auto_summary.txt`), `--verbose`.

On each story transition, `ig_stories_auto.py` polls the URL rapidly (`50ms`) and pauses playback immediately before checking for ads or downloading so short stories (≤ 2s) do not auto-advance first. If a story stays on the same slide for `--stuck-timeout` seconds (e.g., stories longer than 5 minutes), it presses Next / `ArrowRight` and waits `3` seconds before declaring the run stuck and notifying Discord.

---

## Running `ig_posts_auto.py`

```bash
# Dry run (walks all rows, logs tile counts and would-be delays without clicking or sleeping)
uv run chrome_extension_media_downloader/ig_posts_auto.py \
  --url https://www.instagram.com/<user>/ --dry-run

# Real run (randomized 5-30s between posts, 5-10 whole minutes between rows)
uv run chrome_extension_media_downloader/ig_posts_auto.py \
  --url https://www.instagram.com/<user>/
```

| Flag | Description |
| :--- | :--- |
| `--url <URL>` | Target profile URL (`https://www.instagram.com/<user>/`) or Saved collection URL (`https://www.instagram.com/<user>/saved/all-posts/` or `/<user>/saved/<collection>/<id>/`; overrides `IG_URL` in `.env`) |
| `--batch-size <N>` | Optional number of posts/reels per batch (default: one visual grid row) |
| `--delay-min <min>` | Minimum randomized whole-minute delay between rows/batches (default: `5`) |
| `--delay-max <min>` | Maximum randomized whole-minute delay between rows/batches (default: `10`) |
| `--item-delay-min <sec>` | Minimum randomized whole-second delay between posts/reels in a row/batch (default: `5`) |
| `--item-delay-max <sec>` | Maximum randomized whole-second delay between posts/reels in a row/batch (default: `30`) |
| `--max-rows <N>` | Optional cap on the number of rows to process in this run |
| `--dry-run` | Walk all rows and log actions without clicking download, sleeping, or posting to Discord |
| `--webhook-url <URL>` | Override `IG_DISCORD_WEBHOOK_URL` |
| `--profile-dir <path>` | Override `IG_CHROME_PROFILE_DIR` (default: `~/.mediadownloader-chrome-profile`) |
| `--cdp-port <port>` | Override `IG_CDP_PORT` (default: `9222`; `9225` for `ig_select*.py`) |
| `--stuck-timeout <sec>` | Seconds to wait for a post's download toast before alerting Discord and exiting (default: `300`) |
| `--log-file <path>` | Session log file, overwritten each run (default: `ig_posts_auto.log`) |
| `--summary-file <path>` | Plain-text summary file, overwritten each run and updated after every download (default: `ig_posts_auto_summary.txt`) |
| `--state-dir <path>` | Directory for per-profile pause/resume checkpoint files (default: `.state/`) |
| `--fresh` | Ignore and clear any saved pause/resume checkpoint for this profile |
| `--verbose` | Enable debug logging (also prints all browser console logs to the terminal) |

To pause a CLI run cleanly after the current row, send `SIGUSR1` (`pkill -USR1 -f ig_posts_auto.py` or `kill -USR1 <pid>`). Re-running the same URL checks for new items and retries unfinished ones. Profile Posts and Reels share `.state/ig_posts_<user>.txt` and `.state/ig_posts_<user>.json` (deduplicated by shortcode across `/p/` and `/reel/` links), so a reel already downloaded from the Posts grid is skipped on a Reels run. Saved folders use `.state/ig_saved_<folder>.txt` and `.state/ig_saved_<folder>.json` (e.g. `ig_saved_all-posts.*`). Legacy `.state/posts_<user>.*`, `.state/reels_<user>.*`, and `.state/saved_<user>_<key>.*` files are read automatically when no new-format file exists yet.

Full scan first waits up to 24 seconds for the first grid tiles to appear. At the bottom it checks for new tiles for another 24 seconds, extending the wait while the grid grows. During downloads it verifies the permalink and waits for the extension’s download button to become ready. A slow or limited feed can only expose the items Instagram makes available during the scan.

A post counts as downloaded when the extension confirms a positive saved count matching the expected count. A date-setting warning can still accompany a complete file save. Partial or unconfirmed downloads remain eligible. Retrying an Instagram carousel downloads the whole post again, so an already saved file may get a second copy. Older checkpoints with recorded count mismatches are repaired on load. Dry runs leave the inventories and completion records untouched.

---

## Running `ig_reels_auto.py`

Same flags and behavior as `ig_posts_auto.py`, targeting a profile's Reels tab. You can pass either a profile URL (`https://www.instagram.com/<user>/` — `/reels/` is appended automatically) or a direct `/reels/` URL. Default log: `ig_reels_auto.log`, default summary: `ig_reels_auto_summary.txt`:

```bash
# Dry run (passing a profile URL automatically opens /reels/)
uv run chrome_extension_media_downloader/ig_reels_auto.py \
  --url https://www.instagram.com/<user>/ --dry-run

# Real run
uv run chrome_extension_media_downloader/ig_reels_auto.py \
  --url https://www.instagram.com/<user>/
```

---

## Running `ig_highlights_auto.py`

Accepts either a profile URL (downloads all highlights discovered on that profile) or a specific highlight URL (`/stories/highlights/<id>/`), with default log `ig_highlights_auto.log` and summary `ig_highlights_auto_summary.txt`:

```bash
# Dry run on all highlights of a profile
uv run chrome_extension_media_downloader/ig_highlights_auto.py \
  --url https://www.instagram.com/<user>/ --dry-run

# Download all highlights of a profile
uv run chrome_extension_media_downloader/ig_highlights_auto.py \
  --url https://www.instagram.com/<user>/

# Download one specific highlight
uv run chrome_extension_media_downloader/ig_highlights_auto.py \
  --url https://www.instagram.com/stories/highlights/<id>/
```

---

## Running `ig_select.py` (Selective Post/Reel Picker + Batched Downloader)

```bash
# Launch standalone TUI (defaults to CDP port 9225, editable in the TUI or via --cdp-port)
uv run chrome_extension_media_downloader/ig_select.py

# Or pre-fill a profile URL and port
uv run chrome_extension_media_downloader/ig_select.py \
  --url https://www.instagram.com/<user>/ --cdp-port 9225
```

1. **Manual Add (in TUI)**: Paste newline-separated post/reel URLs (e.g. `https://www.instagram.com/<user>/p/<code>/` or `https://www.instagram.com/<user>/reel/<code>/`) into the **Manual Add** box and click **Add Pasted URLs to JSON List** — URLs are automatically normalized, deduplicated, and merged into `chrome_extension_media_downloader/lists/<user>.json` (git-ignored).
2. **Select in Chrome**: Click **Open Chrome & Select** and click **`+`** in the top-left corner of any post/reel tile (it turns into a green **`✓ #N`** with a green outline and immediately saves to the JSON list; clicking **`✓`** removes it; clicking the tile itself still opens the post normally, and the bottom-left HUD offers **`+ Add Current Post`** while previewing).
3. **Download in the same Chrome window**: Click **`Start Download`** in Chrome's floating bar, press `d` in the TUI, or click **Download List Now** on the Setup screen. Pending URLs are downloaded in batches of 5 (5–30s random delay between posts, 5–10m random delay between batches). Completed items stay recorded inside `lists/<user>.json` (showing **`✓ Done`** in Chrome), so adding new URLs later skips already-downloaded posts automatically unless you check **Start fresh** (`--fresh`).

---

## Download X photos and videos with `twitter_auto.py`

Run from the repository root in WSL or Linux with a desktop display:

```bash
uv run chrome_extension_media_downloader/twitter_auto.py

# Pre-fill a target and post limit
uv run chrome_extension_media_downloader/twitter_auto.py --url https://x.com/NASA --max-posts 3
```

The interactive launcher reads the same `.env` as `twitter_posts_auto.py`. Enter a target URL and optional limits, choose **Scan source** and **Download**, then select **Start**. The live panes match `ig_auto.py`: timestamped (`HH:MM:SS`) live log (`twitter_posts_auto.log`, including browser console/page errors) on the left and live summary (`twitter_posts_auto_summary.txt`, with itemized batch results and a bottom `Summary:` block showing elapsed time, expected vs saved `MATCH`/`MISMATCH`, and issue counts) on the right, both persisted next to the script and overwritten each run. Both panes follow new output at the bottom and hold their scroll position while you read earlier lines. Turn off **Show live log alongside summary** for a full-width summary. On a profile run, press **p** to pause after the current download, then press **r** to set up another run and start again with the same URL. `twitter_posts_auto.py` also accepts `--log-file`, `--summary-file`, and `--verbose`.

The same downloader is available directly from the command line:

```bash
# Try up to 20 unfinished posts from a profile's Posts tab
uv run chrome_extension_media_downloader/twitter_posts_auto.py --url https://x.com/NASA --max-posts 20

# Stream the Photos grid, then switch to the Videos view in the same tab
uv run chrome_extension_media_downloader/twitter_posts_auto.py --url https://x.com/NASA --scan-source media

# Open the Videos view and save only videos
uv run chrome_extension_media_downloader/twitter_posts_auto.py --url https://x.com/NASA --scan-source media --media-type videos

# Save the attachments in a specific post
uv run chrome_extension_media_downloader/twitter_posts_auto.py --url https://x.com/HANDLE/status/POST_ID

# Follow a same-author photo/video thread (walks up to the top post, stops if the author branches)
uv run chrome_extension_media_downloader/twitter_posts_auto.py --url https://x.com/HANDLE/status/POST_ID --thread

# Stream and download media from X viewing history (Scan as you go, optional --thread)
uv run chrome_extension_media_downloader/twitter_posts_auto.py --url https://x.com/i/history --thread

# Download media from an X search query (f=media is added automatically if missing; supports as-you-go or full-first)
uv run chrome_extension_media_downloader/twitter_posts_auto.py --url 'https://x.com/search?q=from%3AHANDLE+%F0%9F%90%B6&src=typed_query'
```

For a direct post URL (without `/photo/N` or `/video/N`), an X search URL (`/search?q=...`), or `https://x.com/i/history`, check **Follow self-thread** in `twitter_auto.py` or pass `--thread` on the CLI. The worker walks upward to the topmost contiguous post by the same author, then follows linear same-author continuations downward (skipping text-only replies and ignoring other users' replies). If the author has multiple separate direct replies under a post, thread discovery stops after that post and downloads the linear chain collected so far.

`https://x.com/search?q=...` automatically normalizes the URL to include `f=media` (handling percent-encoded or literal Unicode/emoji queries), scans the search media grid across matched authors in either **Scan as you go** or **Full scan first** mode, saves per-query progress in `.state/x_search_<slug>_<hash>.json` (with Pause/Resume and **Start fresh** / `--fresh`), and keeps a link inventory in `.state/x_search_<slug>_<hash>.txt`.

`https://x.com/i/history` runs strictly in **Scan as you go** mode, downloading media posts from any author as it scrolls, saving progress in `.state/x_history.json` (with Pause/Resume and **Start fresh** / `--fresh`), and keeping a link inventory in `.state/x_history.txt`. When `--thread` is enabled on `/i/history`, each unfinished media post is expanded on the reusable detail tab while the History tab holds its scroll position, deduplicating posts that belong to the same thread.

**Posts** is the default scan source. With **Scan as you go**, it processes the visible posts before scrolling. **Media** saves photos from the Photos grid, then opens the Videos view with a full navigation. Choose **Photos only** or **Videos only** to limit which files are saved. In Media mode, each of these choices opens just the matching view.

The worker uses the standard Media Downloader extension. It clicks the post or grid button for batches and uses viewer buttons when a type filter or file limit requires a subset. If the extension reports a partial batch, the worker retries available attachments individually. A retry can save a second copy because the toast reports how many files saved. By default, the worker downloads in place when it can. When a permalink or attachment viewer is needed, it opens one reusable detail tab and keeps the listing at its current scroll position. Unconfirmed attachment counts leave the post eligible for another run.

**Full scan first** discovers the selected Posts, Media Photos, or Media Videos links before the first download. With both media types selected in Media mode, it scans both views before unloading the listing. It then uses that tab to download the collected links. Before downloading a permalink, the worker waits for the post, its extension button, and the attachments already seen in the listing or checkpoint. Post and file limits apply to the download phase. Both X entry points accept `--scan-mode full-first` and `--scan-mode as-you-go`.

Omit `--max-posts` to process the media posts X makes available. The post cap counts distinct attempted posts, including failures, and can stop a Media run during the Photos pass. The optional `--limit` caps saved files across photos and videos. A `/status/POST_ID/photo/N` or `/status/POST_ID/video/N` URL selects one attachment. The extension controls filenames and the save location, usually `~/Downloads/x.com/`.

The scan ends after four scroll attempts that each go 10 seconds without a change in scroll position or visible posts. It continues sooner when new posts appear.

Downloads default to batches of five attempted posts. Inside a batch, the worker waits a random 5–30 seconds between download actions, including individual retries. Before the next batch, it waits a random 5–10 minutes in place of the short delay. Completed posts skipped from a checkpoint do not count toward the batch. Delays appear in the live log and summary, and you can pause while waiting. The worker finishes as soon as it reaches the run's limit or runs out of work.

Open **Download pacing** in the launcher to change these values. When changed in the launcher and you click **Start**, the updated values are saved to `.env` (`X_BATCH_SIZE`, `X_ITEM_DELAY_MIN`, `X_ITEM_DELAY_MAX`, `X_DELAY_MIN`, `X_DELAY_MAX`) and loaded automatically on future runs of both `twitter_auto.py` and `twitter_posts_auto.py`. Both entry points also accept `--batch-size`, `--item-delay-min` and `--item-delay-max` in seconds, and `--delay-min` and `--delay-max` in minutes (CLI flags override `.env`). Set both ends of a range to the same value for a fixed wait, or set both to `0` to disable that wait.

For a profile run, check **Include reposts with media** to include official reposts shown on the Posts tab. The box starts unchecked. When a repost is selected, the original post's attachments are saved and its post ID is recorded in the profile's checkpoint. Use `--include-reposts` when running the worker directly.

Each profile scan appends unique permalinks (deduplicated by post ID) to `.state/x_posts_<handle>.txt` across scan sources and media types. Profile runs share confirmed attachment progress in `.state/x_posts_<handle>.json` beside the script across scan sources and media types (automatically falling back to legacy `.state/x_photos_<handle>.json` and `.state/x_<handle>_*.txt` files if present). Press **Ctrl+C** to pause after the current download finishes. On rerun, the script scans from the top for new posts, skips confirmed files, and retries unfinished attachments. A finished Photos pass leaves videos eligible, including with older photo-only checkpoints. Progress remains after a full run so the same command can catch future posts. Use `--state-dir` to keep an independent record. Direct post and attachment commands save on each invocation.

The launcher shows saved progress below the profile URL and labels the main button **Resume**. To start over, check **Start fresh** and then click **Start fresh**. The worker backs up the old checkpoint as `.state/x_posts_<handle>.before-fresh-*.json` and writes new progress to the active checkpoint. A fresh run can save new copies of previously downloaded media. The worker CLI accepts `--fresh` for the same behavior.

Chrome opens visibly with a dedicated profile at `~/.mediadownloader-x-chrome-profile` and listens on `127.0.0.1:9223`. The script loads the unpacked extension from `~/chrome-extensions/media-downloader`. Chrome stays open so the profile can retain your X session. If X asks you to sign in, complete it in the Chrome window. Use `--setup-only` to leave a sign-in tab open before downloading.

`twitter_posts_auto.py` reads the `.env` file beside the script. Set `X_URL` to omit `--url` and `X_CDP_PORT` to set the debugging port. The profile comes from `X_CHROME_PROFILE_DIR`, then `CHROME_PROFILE_DIR`, then the dedicated X profile path above. When attaching to a browser that is already open, the debugging port selects its profile. Set `EXTENSION_DIR` to use a different unpacked extension folder.

Set `X_DISCORD_WEBHOOK_URL` to receive X download notifications matching the Instagram scripts' format (per-item download failures, warnings, media-count mismatches, unconfirmed attachment counts, plus run pause, completion, and fatal error alerts). If it is empty, the script uses `DISCORD_WEBHOOK_URL`. CLI flags (`--url`, `--cdp-port`, `--profile-dir`, `--extension-dir`, and `--webhook-url`) override their `.env` values.
