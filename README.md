# YouTube Comment Watcher (Multi-Channel)

Automated comment watcher & replier for 4 YouTube channels using **YouTube Data API v3** + **Gemini**. Designed to run safely on a **public** GitHub repository via `cron-job.org` or manual `workflow_dispatch` — zero tokens, emails, or runtime state are committed to git.

## What It Does
- Posts **1 authentic, debate-sparking first comment** on any new video/Short that doesn't already have a creator comment.
- Replies to **real viewer comments** (up to **2 creator replies per thread**) grounded in the video title, description, and the commenter's exact words.
- Matches the commenter's language automatically (English, Hindi/Devanagari, Hinglish, etc.) and uses a unique creator voice per channel.
- Skips spam links and enforces anti-slop filters, emoji checks, and opener variety.

## GitHub Secrets Required
Under **Settings → Secrets and variables → Actions → Secrets**:
- `YT_TOKEN_ND_EXPLAINS` — base64-encoded OAuth token pickle
- `YT_TOKEN_SOULBOUND_STUDIO` — base64-encoded OAuth token pickle
- `YT_TOKEN_RENUS_DIVINE_DIARY` — base64-encoded OAuth token pickle
- `YT_TOKEN_SIMPLY_EXPLAINED_3D` — base64-encoded OAuth token pickle
- `GEMINI_API_KEY` — Gemini API key

## Repository Variables (Optional)
Under **Settings → Secrets and variables → Actions → Variables**:
- `DRY_RUN` — `1` (preview only, default) or `0` (post live)
- `GEMINI_MODEL` — defaults to `gemini-3.5-flash-lite`
- `GEMINI_FALLBACK_MODEL` — defaults to `gemini-2.5-flash`

## Recommended Schedule
Trigger via `cron-job.org` every **30 minutes** (`*/30 * * * *`) to stay comfortably under YouTube's 10,000 units/day Data API quota.
