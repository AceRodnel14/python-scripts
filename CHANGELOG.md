# Changelog

## 0.17.4 - 2026-12-14
- Fixed X multi-media and carousel downloads to detect all photos and videos in a post, download from the post itself instead of opening individual media viewer pages, and allow extra time for multi-file downloads to finish.

## 0.17.3 - 2026-12-13
- Improved X media grid downloads to save tiles directly in visual order without opening extra tabs when unnecessary, and fixed the saved post counter. (MR !25)

## 0.17.2 - 2026-12-13
- Fixed a timing issue on X post pages where downloads could time out before the page finished loading click handlers. (MR !24)

## 0.17.1 - 2026-12-13
- Standardized saved progress and state filenames across Instagram and X downloaders, and improved pause and stuck-recovery handling for Instagram Stories. (MR !23)

## 0.17.0 - 2026-12-12
- Added the Jellyfin tools package for matching and moving subtitle files to video folders and organizing media into folders. (MR !22)

## 0.16.0 - 2026-12-12
- Added automatic backup and post-fix verification to the media compliance checker so original files are safely preserved if a metadata fix fails. (MR !21)
- Saved download pacing preferences in the environment configuration file so they persist across runs. (MR !21)

## 0.15.0 - 2026-12-10
- Added support for platform-tagged timestamps and timezone offsets in media filenames, live progress tracking, a one-click metadata fix button, and proper MP4 UTC timestamp compliance. (MR !20)

## 0.14.0 - 2026-12-10
- Added X search media downloading, an interactive terminal interface for checking media metadata compliance, and a unified project workspace layout. (MR !19)

## 0.13.0 - 2026-12-09
- Added Discord notifications, X thread and download history support, and Instagram Saved collections downloading, while aligning logs, summaries, and pacing across Instagram and X launchers. (MR !18)

## 0.12.1 - 2026-12-08
- Added total post and attachment counts to X download progress logs and live status display. (MR !17)

## 0.12.0 - 2026-12-07
- Added automatic Media Downloader extension checks (date writing and helper verification) before Instagram and X runs, plus an option to force-reload the extension. (MR !16)

## 0.11.1 - 2026-12-07
- Fixed attachment count confirmation on X post pages so partial or filtered downloads retry accurately. (MR !15)

## 0.11.0 - 2026-12-07
- Added a manual browser launch option for setting up Instagram and X profiles directly in Chrome. (MR !14)

## 0.10.0 - 2026-12-07
- Added selectable profile scan modes (scan everything first or download as you scroll) for Instagram and X, and fixed Instagram Story ad skipping. (MR !13)

## 0.9.0 - 2026-12-05
- Added native X video downloading alongside photos, with photo-only and video-only modes and shared resume progress. (MR !12)

## 0.8.0 - 2026-12-05
- Added Resume and Start Fresh controls to the X launcher with saved progress counts and checkpoint recovery. (MR !11)

## 0.7.0 - 2026-12-05
- Added configurable batch sizes and randomized pacing delays between X downloads to avoid rate limits. (MR !10)

## 0.6.0 - 2026-12-05
- Added the X (Twitter) photo downloader launcher and worker with sign-in checks, pause/resume controls, and resumable checkpoints. (MR !9)

## 0.5.0 - 2026-12-05
- Added the selective Instagram downloader (`ig_select`) for queuing specific posts or reels directly from the browser or pasted links. (MR !8)

## 0.4.0 - 2026-12-02
- Added auto-scrolling live log panes and end-of-run summary statistics to the Instagram auto-downloaders. (MR !7)

## 0.3.3 - 2026-12-02
- Restored Chrome's normal download handling across all Instagram auto-downloaders so files save with proper names in the expected folder. (MR !6)

## 0.3.2 - 2026-12-01
- Fixed an issue where Instagram Stories right after an ad could be skipped accidentally, and added a brief pause before downloading each story. (MR !5)

## 0.3.1 - 2026-12-01
- Improved Stop and Quit behavior in the Instagram launcher to cleanly stop background tasks and close launched browser windows, and added story ad skipping. (MR !4)

## 0.3.0 - 2026-12-01
- Added pause and resume controls for Instagram Posts and Reels downloads and improved slide detection during Stories playback. (MR !3)

## 0.2.0 - 2026-11-30
- Added clipboard copy buttons for logs and summaries, a default Instagram URL fallback, and extension readiness checks in the Instagram launcher. (MR !2)

## 0.1.0 - 2026-11-30
- Modernized the repository with unified Python packaging, automated tests and CI checks, and introduced the Instagram auto-downloader suite (Posts, Reels, Stories, Highlights, and interactive terminal launcher). (MR !1)
