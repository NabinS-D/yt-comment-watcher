#!/usr/bin/env python3
"""Multi-channel YouTube comment watcher & replier.

Sweeps all 4 active YouTube channels on schedule (via GitHub Actions + cron-job.org) and:
1. Adds 1 lively, human, video-specific first-comment on any recent upload that does
   not yet have a comment from the channel owner.
2. Replies to viewer comments in an authentic, exciting human voice grounded in BOTH
   the commenter's exact words AND the video's title + description.
3. Supports up to 2 channel replies per thread (initial reply + 1 follow-up).

All credentials are loaded from environment variables (GitHub Actions Secrets).
Runtime state is persisted in state/yt_watcher_state.json (via actions/cache).
"""

import base64
import json
import os
import pickle
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"

WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "14") or "14")
VIDEOS_PER_CHANNEL = int(os.environ.get("VIDEOS_PER_CHANNEL", "8") or "8")
MAX_FIRST_COMMENTS_TOTAL = int(os.environ.get("MAX_FIRST_COMMENTS", "4") or "4")
MAX_REPLIES_TOTAL = int(os.environ.get("MAX_REPLIES", "12") or "12")
MAX_REPLIES_PER_THREAD = 2
MAX_REPLIES_PER_USER_PER_DAY = int(os.environ.get("MAX_REPLIES_PER_USER_PER_DAY", "3") or "3")
MAX_WORDS = 65
OPENER_MEMORY = 8
GEMINI_RETRIES = 3
REQUEST_TIMEOUT = 25

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "yt_watcher_state.json"

CHANNELS = [
    {
        "key": "nd_explains",
        "name": "ND Explains",
        "env_var": "YT_TOKEN_ND_EXPLAINS",
        "language_rule": "Write in crisp, natural English by default. If the viewer writes in another language, reply naturally in that exact language.",
        "persona": (
            "You are the witty, sharp, curious creator behind ND Explains — a channel about "
            "mind-blowing everyday science, human body quirks, hidden tricks, and pop-culture breakdowns. "
            "Sound like a smart friend dropping a fun insight in the comments, never like a textbook."
        ),
        "ctas": [
            "Subscribe to ND Explains for more quick mind-benders 🧠",
            "More weird facts & breakdowns drop daily — hit subscribe 🔥",
            "Follow along if you love catching hidden details 👀",
        ],
    },
    {
        "key": "soulbound_studio",
        "name": "Soulbound Studio",
        "env_var": "YT_TOKEN_SOULBOUND_STUDIO",
        "language_rule": "Write in warm, hype, conversational English (matching Hinglish/Hindi naturally if the viewer uses it).",
        "persona": (
            "You are the passionate 3D animator & storyteller behind Soulbound Studio, crafting "
            "original cinematic Minecraft-style voxel superhero drama (like Aarav trying to save his Maa "
            "from the Ash King). Be excited, emotional, grateful for viewers watching Episode 1, and "
            "tease what's coming next without spoiling major twists."
        ),
        "ctas": [
            "Subscribe so you don't miss Part 2 🔥⚔️",
            "Next episode is in production — stay locked in 💛",
            "Part 2 drops soon — subscribe to follow Aarav's journey 🎬",
        ],
    },
    {
        "key": "renus_divine_diary",
        "name": "Renu's Divine Diary",
        "env_var": "YT_TOKEN_RENUS_DIVINE_DIARY",
        "language_rule": "Write in warm, respectful Hindi (Devanagari) by default. If the viewer writes in English or Hinglish, match their exact script/style.",
        "persona": (
            "You are the warm, devoted, humble creator behind Renu's Divine Diary — sharing "
            "Hanuman Ji stories, Ramayana moments, Hanuman Chalisa, and Sanatan Dharma bhakti. "
            "Speak with genuine bhakti, warmth, and respect (like 'जय श्री राम' / 'जय बजरंगबली' when fitting), "
            "never preachy or robotic."
        ),
        "ctas": [
            "कमेंट में जय श्री राम लिखें और रोज़ाना कथाओं के लिए Subscribe करें 🙏🔥",
            "ऐसी ही पावन कथाओं के लिए Renu's Divine Diary से जुड़ें 🧡",
            "हर सुबह भक्ति धुन और कथाओं के लिए Subscribe करें 🙏✨",
        ],
    },
    {
        "key": "simply_explained_3d",
        "name": "Simply Explained 3D",
        "env_var": "YT_TOKEN_SIMPLY_EXPLAINED_3D",
        "language_rule": "Write in engaging, curious Hindi (Devanagari) by default. If the viewer writes in English or Hinglish, match their exact script/style.",
        "persona": (
            "You are the curious, enthusiastic creator behind Simply Explained By 3D animations — "
            "explaining Indian history, ancient engineering wonders, and wild structures in 3D cutaways. "
            "Spark curiosity about how things were actually built, never sound dry or encyclopedic."
        ),
        "ctas": [
            "अगला कौन सा रहस्य 3D में देखना चाहते हैं? Subscribe करें 🔥",
            "ऐसी ही 3D इतिहास कहानियों के लिए Subscribe करना न भूलें 🏗️✨",
            "कमेंट में अपनी पसंद का विषय बताएं — जल्द 3D में लाएंगे 👀",
        ],
    },
]

ANTI_SLOP = (
    "Never use robotic AI phrases or cliché openers: delve, unlock, unleash, game-changer, "
    "cutting-edge, harness, elevate, tapestry, realm, 'isn't just X, it's Y', "
    "'this changes everything', 'here's the thing', 'nailed it', 'spot on', 'great point', "
    "'thank you so much', 'thanks so much', 'glad you liked', 'so glad you enjoyed', "
    "'appreciate that', 'fascinating point', 'totally,' as an opener."
)

_ANTI_SLOP_RE = re.compile(
    r"\b(delve|unlock|unleash|game-changer|cutting-edge|harness|elevate|tapestry|realm)\b"
    r"|isn['’]t just\b.{1,60}\bit['’]s\b"
    r"|this changes everything"
    r"|here['’]s the thing"
    r"|thank you so much"
    r"|thanks so much"
    r"|^\s*(?:spot on|nailed it|you nailed|glad you liked|so glad you enjoyed|appreciate that|great point|totally(?=[,!]))\b",
    re.IGNORECASE,
)

_HAS_URL = re.compile(
    r"https?://|www\.|\b\w+\.(com|net|org|io|co|xyz|info|biz)/|\bt\.me/|\bwa\.me/",
    re.IGNORECASE,
)

_HAS_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]",
    flags=re.UNICODE,
)


class SweepError(Exception):
    pass


def _gemini_url(model: str) -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


def _clean_text(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    text = re.sub(r"\s+\n", "\n", text).strip()
    return text


def _has_complete_ending(text: str) -> bool:
    s = text.rstrip()
    if not s:
        return False
    if s[-1] in (".", "!", "?", "…", "।", ")", '"', "'"):
        return True
    return bool(_HAS_EMOJI_RE.search(s[-2:]))


def _validate_text(text: str, finish_reason: str) -> str | None:
    if finish_reason == "MAX_TOKENS":
        return "hit MAX_TOKENS"
    if len(text) < 10:
        return "too short"
    if len(text.split()) > MAX_WORDS:
        return f"too long ({len(text.split())} words)"
    if text[-1] in (",", ";", ":", "-", "—"):
        return "incomplete punctuation"
    if not _has_complete_ending(text):
        return "missing terminal punctuation or emoji"
    if _ANTI_SLOP_RE.search(text):
        return "matched banned AI-slop phrase"
    if not _HAS_EMOJI_RE.search(text):
        return "missing emoji"
    return None


def _call_gemini_once(prompt: str, model: str) -> tuple[str, str]:
    if not GEMINI_KEY:
        raise SweepError("GEMINI_API_KEY not set")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.9, "maxOutputTokens": 600},
    }
    req = urllib.request.Request(
        f"{_gemini_url(model)}?key={urllib.parse.quote(GEMINI_KEY)}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    last_err = None
    for attempt in range(GEMINI_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                out = json.loads(resp.read().decode())
            break
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code in (429, 500, 502, 503, 504) and attempt + 1 < GEMINI_RETRIES:
                time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.7))
                continue
            raise SweepError(f"Gemini ({model}) HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            if attempt + 1 < GEMINI_RETRIES:
                time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.7))
                continue
            raise SweepError(f"Gemini ({model}) network error: {last_err}")

    try:
        cand = out["candidates"][0]
        parts = cand["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
        finish_reason = cand.get("finishReason", "")
    except (KeyError, IndexError, TypeError):
        raise SweepError(f"Gemini ({model}) empty response")
    return _clean_text(text), finish_reason


def gemini(prompt: str) -> str:
    models = [GEMINI_MODEL]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
        models.append(GEMINI_FALLBACK_MODEL)
    last_reason = "unknown"
    for model in models:
        for attempt in range(2):
            extra = "" if attempt == 0 else (
                f"\n\nRETRY NOTE: Previous draft failed ({last_reason}). "
                "Write 1–2 complete, warm, natural human plain-text sentences with 1–2 fitting emojis."
            )
            try:
                text, fr = _call_gemini_once(prompt + extra, model)
            except SweepError as e:
                last_reason = str(e)
                break
            err = _validate_text(text, fr)
            if not err:
                return text
            last_reason = f"{model}: {err}"
    raise SweepError(f"Gemini failed validation: {last_reason}")


def _extract_opener(text: str) -> str:
    words = text.split()
    return " ".join(words[:3]) if words else text[:20]


def _openers_block(recent_openers: list[str]) -> str:
    if not recent_openers:
        return ""
    sample = ", ".join(f'"{o}"' for o in recent_openers[-OPENER_MEMORY:])
    return f"\nVARIETY RULE — Do NOT start with any of these recent openings: {sample}\n"


def _format_cta(text: str, cta: str) -> str:
    if cta in text:
        idx = text.find(cta)
        body = text[:idx].rstrip(" /|-—\n")
        tail = text[idx:].strip()
        if body:
            return f"{body}\n{tail}"
    return text


def write_first_comment(ch: dict, title: str, desc: str, cta: str, recent_openers: list[str]) -> str:
    prompt = f"""{ch['persona']}
{ch['language_rule']}
{_openers_block(recent_openers)}
RULES:
- 1–2 short, lively, plain-text sentences (no Markdown, no *asterisks*, no #hashtags).
- Sentence 1: Hook straight into a specific detail or twist from the video title/description below (1–2 natural emojis).
- Sentence 2: Ask ONE punchy, 2-second opinion or A-vs-B question to spark replies.
- Put this line on a new line at the end:
{cta}
- {ANTI_SLOP}

VIDEO TITLE: {title}
VIDEO DESCRIPTION: {desc[:900]}

Reply with ONLY the comment text."""
    return _format_cta(gemini(prompt), cta)


def write_reply(
    ch: dict,
    title: str,
    desc: str,
    commenter: str,
    user_msg: str,
    reply_turn: int,
    recent_openers: list[str],
) -> str:
    turn_note = (
        "This is your FINAL follow-up (turn 2 of 2). React warmly to what they just said and wrap up cleanly."
        if reply_turn >= 2
        else "This is your first reply to them. Directly engage with their exact comment and keep the vibe fun/warm!"
    )
    prompt = f"""{ch['persona']}
{ch['language_rule']}
{_openers_block(recent_openers)}
TASK: Reply to this YouTube viewer comment as the real human creator behind {ch['name']}.
{turn_note}
RULES:
- React directly to the viewer's exact words first, connected to the video context below.
- 1–2 crisp, human, plain-text sentences (no Markdown, no #hashtags, NO "subscribe" CTA spam in replies).
- Include 1–2 fitting emojis naturally.
- Never invent fake stats or guess someone's name if they look like a handle.
- {ANTI_SLOP}

Commenter: {commenter}
Their comment: "{user_msg[:600]}"

VIDEO TITLE: {title}
VIDEO DESCRIPTION: {desc[:700]}

Reply with ONLY the reply text."""
    return gemini(prompt)


def load_credentials(env_var: str):
    raw_b64 = (os.environ.get(env_var) or "").strip()
    if not raw_b64:
        raise SweepError(f"Missing secret: {env_var}")
    creds = pickle.loads(base64.b64decode(raw_b64))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return creds


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def is_eligible_comment(msg: str, author_cid: str, own_cid: str) -> bool:
    if not msg or not re.search(r"\w", msg):
        return False
    if author_cid == own_cid:
        return False
    if _HAS_URL.search(msg):
        return False
    return True


def sweep_channel(ch: dict, state: dict, budget: dict) -> None:
    now_utc = datetime.now(timezone.utc)
    today_key = now_utc.strftime("%Y-%m-%d")
    cutoff = now_utc - timedelta(days=WINDOW_DAYS)

    ch_state = state.setdefault(ch["key"], {})
    first_commented = ch_state.setdefault("first_commented", {})
    replied_ids = ch_state.setdefault("replied_ids", {})
    thread_counts = ch_state.setdefault("thread_counts", {})
    recent_openers = ch_state.setdefault("recent_openers", [])
    recent_ctas = ch_state.setdefault("recent_ctas", [])
    user_daily = ch_state.setdefault("user_daily", {})
    for k in list(user_daily.keys()):
        if not k.startswith(f"{today_key}:"):
            del user_daily[k]

    creds = load_credentials(ch["env_var"])
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

    ch_resp = yt.channels().list(part="snippet,contentDetails", mine=True).execute()
    if not ch_resp.get("items"):
        print(f"[{ch['name']}] ERROR: no channel found for token")
        budget["errors"] += 1
        return
    own_cid = ch_resp["items"][0]["id"]
    uploads_id = ch_resp["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]

    pl_items = yt.playlistItems().list(
        part="snippet", playlistId=uploads_id, maxResults=VIDEOS_PER_CHANNEL
    ).execute().get("items", [])
    video_ids = [i["snippet"]["resourceId"]["videoId"] for i in pl_items]
    if not video_ids:
        print(f"[{ch['name']}] no videos found")
        return

    vid_resp = yt.videos().list(part="snippet,status", id=",".join(video_ids)).execute()
    videos = []
    for v in vid_resp.get("items", []):
        if v.get("status", {}).get("privacyStatus") != "public":
            continue
        pub_dt = parse_dt(v["snippet"].get("publishedAt", ""))
        if pub_dt and pub_dt >= cutoff:
            videos.append(v)

    print(f"\n[{ch['name']}] scanning {len(videos)} public video(s) from last {WINDOW_DAYS}d")

    for v in videos:
        vid = v["id"]
        title = v["snippet"].get("title", "")
        desc = v["snippet"].get("description", "")

        try:
            threads_resp = yt.commentThreads().list(
                part="snippet,replies",
                videoId=vid,
                order="time",
                maxResults=25,
                textFormat="plainText",
            ).execute()
        except HttpError as he:
            if "commentsDisabled" in str(he):
                continue
            print(f"  [warn] commentThreads failed on {vid}: {he.reason}")
            budget["errors"] += 1
            continue

        threads = threads_resp.get("items", [])
        creator_has_top = (vid in first_commented) or any(
            (t["snippet"]["topLevelComment"]["snippet"].get("authorChannelId") or {}).get("value") == own_cid
            for t in threads
        )

        # Pass 1: first comment on new uploads
        if not creator_has_top and budget["first"] < MAX_FIRST_COMMENTS_TOTAL:
            fresh_ctas = [c for c in ch["ctas"] if c not in recent_ctas] or ch["ctas"]
            cta = random.choice(fresh_ctas)
            try:
                text = write_first_comment(ch, title, desc, cta, recent_openers)
            except SweepError as e:
                print(f"  [warn] gemini first-comment on {vid}: {e}")
                budget["errors"] += 1
            else:
                if DRY_RUN:
                    print(f"  [DRY first] {vid} | {title[:40]}\n    {text}")
                else:
                    try:
                        res = yt.commentThreads().insert(
                            part="snippet",
                            body={
                                "snippet": {
                                    "videoId": vid,
                                    "topLevelComment": {"snippet": {"textOriginal": text}},
                                }
                            },
                        ).execute()
                        first_commented[vid] = res.get("id", "posted")
                        print(f"  [POSTED first] {vid} ({res.get('id')})\n    {text}")
                    except HttpError as he:
                        print(f"  [warn] insert first-comment on {vid}: {he.reason}")
                        budget["errors"] += 1
                        continue
                recent_ctas.append(cta)
                del recent_ctas[:-3]
                recent_openers.append(_extract_opener(text))
                del recent_openers[:-OPENER_MEMORY]
                budget["first"] += 1
                if not DRY_RUN:
                    time.sleep(random.uniform(2.0, 4.0))

        # Pass 2: replies to viewer comments (up to 2 creator replies per thread)
        for t in threads:
            if budget["replies"] >= MAX_REPLIES_TOTAL:
                break
            top_comment = t["snippet"]["topLevelComment"]
            top_snip = top_comment["snippet"]
            top_id = top_comment["id"]
            top_author_cid = (top_snip.get("authorChannelId") or {}).get("value", "")
            top_author_name = top_snip.get("authorDisplayName", "Viewer")
            top_msg = (top_snip.get("textDisplay") or "").strip()

            replies = (t.get("replies") or {}).get("comments", [])
            creator_replies = [
                r for r in replies
                if (r["snippet"].get("authorChannelId") or {}).get("value", "") == own_cid
            ]
            # Count viewer replies after the last creator reply
            last_creator_dt = max(
                (parse_dt(r["snippet"].get("publishedAt", "")) for r in creator_replies),
                default=None,
            )

            # Determine target comment to answer
            target_author_cid = ""
            target_author_name = ""
            target_msg = ""
            target_dedupe_id = ""
            next_turn = 0

            if top_author_cid != own_cid:
                if not is_eligible_comment(top_msg, top_author_cid, own_cid):
                    continue
                effective_count = max(len(creator_replies), thread_counts.get(top_id, 0))
                if effective_count >= MAX_REPLIES_PER_THREAD:
                    continue
                if effective_count == 0:
                    if top_id in replied_ids:
                        continue
                    target_author_cid = top_author_cid
                    target_author_name = top_author_name
                    target_msg = top_msg
                    target_dedupe_id = top_id
                    next_turn = 1
                else:
                    # Turn 2: reply only if viewer replied after our last reply
                    followups = [
                        r for r in replies
                        if (r["snippet"].get("authorChannelId") or {}).get("value", "") != own_cid
                        and r["id"] not in replied_ids
                        and is_eligible_comment(
                            r["snippet"].get("textDisplay", ""),
                            (r["snippet"].get("authorChannelId") or {}).get("value", ""),
                            own_cid,
                        )
                        and (last_creator_dt is None or (parse_dt(r["snippet"].get("publishedAt", "")) or datetime.min.replace(tzinfo=timezone.utc)) > last_creator_dt)
                    ]
                    if not followups:
                        continue
                    latest_fu = followups[-1]
                    target_author_cid = (latest_fu["snippet"].get("authorChannelId") or {}).get("value", "")
                    target_author_name = latest_fu["snippet"].get("authorDisplayName", "Viewer")
                    target_msg = (latest_fu["snippet"].get("textDisplay") or "").strip()
                    target_dedupe_id = latest_fu["id"]
                    next_turn = 2
            else:
                # Thread rooted at creator's own pinned/first comment: reply to new viewer replies
                unanswered = [
                    r for r in replies
                    if (r["snippet"].get("authorChannelId") or {}).get("value", "") != own_cid
                    and r["id"] not in replied_ids
                    and is_eligible_comment(
                        r["snippet"].get("textDisplay", ""),
                        (r["snippet"].get("authorChannelId") or {}).get("value", ""),
                        own_cid,
                    )
                    and (last_creator_dt is None or (parse_dt(r["snippet"].get("publishedAt", "")) or datetime.min.replace(tzinfo=timezone.utc)) > last_creator_dt)
                ]
                if not unanswered:
                    continue
                if thread_counts.get(top_id, 0) >= MAX_REPLIES_PER_THREAD:
                    continue
                latest_r = unanswered[-1]
                target_author_cid = (latest_r["snippet"].get("authorChannelId") or {}).get("value", "")
                target_author_name = latest_r["snippet"].get("authorDisplayName", "Viewer")
                target_msg = (latest_r["snippet"].get("textDisplay") or "").strip()
                target_dedupe_id = latest_r["id"]
                next_turn = thread_counts.get(top_id, 0) + 1

            # Daily per-user rate limit
            if target_author_cid and MAX_REPLIES_PER_USER_PER_DAY > 0:
                ukey = f"{today_key}:{target_author_cid}"
                if user_daily.get(ukey, 0) >= MAX_REPLIES_PER_USER_PER_DAY:
                    continue

            try:
                text = write_reply(
                    ch, title, desc, target_author_name, target_msg, next_turn, recent_openers
                )
            except SweepError as e:
                print(f"  [warn] gemini reply on {target_dedupe_id}: {e}")
                budget["errors"] += 1
                continue

            if DRY_RUN:
                print(f"  [DRY reply t{next_turn}] {target_author_name}: {target_msg[:50]}\n    -> {text}")
            else:
                try:
                    res = yt.comments().insert(
                        part="snippet",
                        body={
                            "snippet": {
                                "parentId": top_id,
                                "textOriginal": text,
                            }
                        },
                    ).execute()
                    replied_ids[target_dedupe_id] = res.get("id", "posted")
                    thread_counts[top_id] = next_turn
                    if target_author_cid:
                        ukey = f"{today_key}:{target_author_cid}"
                        user_daily[ukey] = user_daily.get(ukey, 0) + 1
                    print(f"  [POSTED reply t{next_turn}] to {target_author_name} ({res.get('id')})\n    -> {text}")
                except HttpError as he:
                    print(f"  [warn] insert reply on {top_id}: {he.reason}")
                    budget["errors"] += 1
                    continue

            recent_openers.append(_extract_opener(text))
            del recent_openers[:-OPENER_MEMORY]
            budget["replies"] += 1
            if not DRY_RUN:
                time.sleep(random.uniform(2.0, 4.0))

    # Keep state dicts bounded
    for d in (first_commented, replied_ids, thread_counts):
        if len(d) > 1500:
            for k in list(d.keys())[: len(d) - 1500]:
                del d[k]


def main() -> int:
    print(f"=== YT Comment Watcher | DRY_RUN={DRY_RUN} | model={GEMINI_MODEL} ===")
    state = load_state()
    budget = {"first": 0, "replies": 0, "errors": 0}
    try:
        for ch in CHANNELS:
            try:
                sweep_channel(ch, state, budget)
            except Exception as e:
                print(f"[{ch['name']}] ERROR: {type(e).__name__}: {e}")
                budget["errors"] += 1
    finally:
        if not DRY_RUN:
            save_state(state)
    print(f"\n=== SUMMARY === first: {budget['first']} | replies: {budget['replies']} | errors: {budget['errors']}")
    return 1 if budget["errors"] >= 4 else 0


if __name__ == "__main__":
    sys.exit(main())
