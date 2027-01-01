# YouTube Comment Watcher

Answers comments on 4 channels like a friendly person who knows the topic. Runs on GitHub Actions, started by cron-job.org. **This repo is public: no tokens, no private data.**

| File | Job |
|---|---|
| `brain.py` | Understands a comment, writes 3 drafts, throws out bad ones, picks the best or stays silent. **Change the voice here** |
| `watcher.py` | Talks to YouTube: finds comments, posts, remembers |
| `preview.py` | Shows old and new answers next to each other. Posts nothing |
| `tests/test_offline.py` | Checks everything without internet. Run it after every change |
| `logs/needs_you.csv` | Comments a real person should answer |
| `logs/voice_examples.json` | Replies Nabin edited on YouTube. The script learns from them by itself |

## How an answer is made
1. **Read**: the comment, the thread, the whole video with times ("2:13" is understood). What do they mean, how do they feel, did we really say what they claim?
2. **Decide**: answer, stay silent, or leave it for Nabin.
3. **Write** 3 different drafts in their language and mood, about as long as their comment.
4. **Hard rules** refuse: numbers that are not in the video, invented stories about us, arguing about taste, flattery, AI words, long dashes, two questions, a second question in a row.
5. **Second look** by another model. Nothing good enough means nothing is posted. After 3 tries it goes to `needs_you.csv`.

## Fixed limits
- Invitation to subscribe: only happy or curious viewers, once per viewer, never twice in a row under one video.
- At most 3 answers per thread, 4 per viewer and day, 6 to 40 minutes after the comment.
- "You got this wrong" goes to `needs_you.csv`, never an excuse from the script.
- "Are you a bot?" is never answered by the script. Nabin answers that himself, honestly.
- Our own channels never answer each other.

## Teach it your voice
Edit any bot reply on YouTube in your own words. At the next run the edit becomes an example for that channel (the last 12 count).

## Settings (GitHub > Settings > Secrets and variables > Actions)
Secrets: `YT_TOKEN_ND_EXPLAINS`, `YT_TOKEN_SOULBOUND_STUDIO`, `YT_TOKEN_RENUS_DIVINE_DIARY`, `YT_TOKEN_SIMPLY_EXPLAINED_3D`, `GEMINI_API_KEY`, optional `GROQ_API_KEY`.
Variables, all optional: `DRY_RUN` (1 = only show, 0 = post), `GEMINI_MODEL` and `GEMINI_SECOND_MODEL` (write, default `gemini-3.6-flash` and `gemini-3.8-flash`), `GROQ_MODEL` (third writer, default `openai/gpt-oss-120b`), `GEMINI_FALLBACK_MODEL` (only checks, default `gemini-3.5-flash-lite`).

Free keys have a daily limit per model. When all three writing models are used up, comments wait for the next run after the reset (midnight Pacific time, 1:45 PM in Nepal in winter). Every preview uses the same limit, so do not run it often. `preview = groq` tests only Groq and leaves the Gemini writing limit alone.
