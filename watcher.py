#!/usr/bin/env python3
"""Multi-channel YouTube comment watcher & replier (transcript-aware, anti-slop).

Sweeps all 4 active YouTube channels on schedule (via GitHub Actions + cron-job.org) and:
1. Adds 1 lively, video-specific first-comment on any recent upload that does
   not yet have a comment from the channel owner.
2. Replies to viewer comments in a sharp, knowledgeable, 100% human creator voice
   grounded in:
   - the commenter's exact words & full thread history,
   - the video's title, description (up to 1500 chars), tags, AND
   - the actual spoken video transcript (cached per video).
3. Supports up to 4 channel replies per thread with adaptive depth (tight 1-2
   sentences for quick comments, substantive 3-5 sentence creator breakdowns
   for deep/multi-paragraph viewer critiques) and skips viewer-to-viewer crosstalk.

All credentials are loaded from environment variables (GitHub Actions Secrets).
Runtime state is persisted in state/yt_watcher_state.json (via actions/cache).
"""

import base64
import csv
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

try:
    from youtube_transcript_api import YouTubeTranscriptApi
except Exception:
    YouTubeTranscriptApi = None

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"
GROQ_FALLBACK_MODEL = os.environ.get("GROQ_FALLBACK_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"

WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "14") or "14")
VIDEOS_PER_CHANNEL = int(os.environ.get("VIDEOS_PER_CHANNEL", "15") or "15")
MAX_FIRST_COMMENTS_TOTAL = int(os.environ.get("MAX_FIRST_COMMENTS", "4") or "4")
MAX_REPLIES_TOTAL = int(os.environ.get("MAX_REPLIES", "12") or "12")
MAX_REPLIES_PER_THREAD = int(os.environ.get("MAX_REPLIES_PER_THREAD", "4") or "4")
MAX_TOTAL_REPLIES_PER_THREAD = int(os.environ.get("MAX_TOTAL_REPLIES_PER_THREAD", "10") or "10")
MAX_REPLIES_PER_USER_PER_DAY = int(os.environ.get("MAX_REPLIES_PER_USER_PER_DAY", "5") or "5")
MIN_COMMENT_AGE_SECONDS = int(os.environ.get("MIN_COMMENT_AGE_SECONDS", "180") or "180")
MAX_WORDS_SHORT = 65
MAX_WORDS_DEEP = 160
DEEP_COMMENT_WORDS = 35
OPENER_MEMORY = 8
GEMINI_RETRIES = 3
REQUEST_TIMEOUT = 25

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "yt_watcher_state.json"
LOG_DIR = Path(__file__).parent / "logs"
ACTIVITY_JSONL = LOG_DIR / "activity_log.jsonl"
ACTIVITY_CSV = LOG_DIR / "activity_log.csv"
ACTIVITY_FIELDS = [
    "timestamp_utc",
    "channel",
    "action",
    "turn",
    "video_id",
    "video_url",
    "video_title",
    "viewer_handle",
    "viewer_comment",
    "our_reply",
    "posted_comment_id",
]

CHANNELS = [
    {
        "key": "nd_explains",
        "name": "ND Explains",
        "env_var": "YT_TOKEN_ND_EXPLAINS",
        "transcript_langs": ["en", "en-US", "en-GB", "hi"],
        "language_rule": "Write in crisp, natural English by default. If the viewer writes in another language, reply naturally in that exact language.",
        "persona": (
            "You are the sharp, well-read human creator behind ND Explains — breaking down "
            "everyday science, human body quirks, hidden tricks, cinema, and pop-culture business. "
            "Talk like a knowledgeable friend who actually researched the script: give real substance, "
            "a sharp angle, or a quick extra detail, never empty hype or textbook filler."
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
        "transcript_langs": ["en", "hi"],
        "language_rule": "Write in warm, grounded, conversational English (matching Hinglish/Hindi naturally if the viewer uses it).",
        "persona": (
            "You are the indie 3D animator & storyteller behind Soulbound Studio, crafting "
            "original cinematic Minecraft-style voxel superhero drama (like Aarav trying to save his Maa "
            "from the Ash King). Talk like a real filmmaker chatting with early fans—appreciate details "
            "they caught, talk craft/story naturally, and tease Part 2 without spoiling twists."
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
        "transcript_langs": ["hi", "en"],
        "language_rule": "Write in warm, respectful Hindi (Devanagari) by default. If the viewer writes in English or Hinglish, match their exact script/style.",
        "persona": (
            "You are the warm, devoted, knowledgeable creator behind Renu's Divine Diary — sharing "
            "Hanuman Ji stories, Ramayana moments, Hanuman Chalisa, and Sanatan Dharma bhakti. "
            "Speak with genuine bhakti, scripture accuracy, and warmth ('जय श्री राम' / 'जय बजरंगबली' when natural), "
            "never preachy, generic, or robotic."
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
        "transcript_langs": ["hi", "en"],
        "language_rule": "Write in engaging, curious Hindi (Devanagari) by default. If the viewer writes in English or Hinglish, match their exact script/style.",
        "persona": (
            "You are the curious, detail-obsessed creator behind Simply Explained By 3D animations — "
            "explaining Indian history, ancient architecture, and wild engineering feats in 3D cutaways. "
            "Reply with real structural/historical insight that makes viewers go 'wait, really?', never dry fluff."
        ),
        "ctas": [
            "अगला कौन सा रहस्य 3D में देखना चाहते हैं? Subscribe करें 🔥",
            "ऐसी ही 3D इतिहास कहानियों के लिए Subscribe करना न भूलें 🏗️✨",
            "कमेंट में अपनी पसंद का विषय बताएं — जल्द 3D में लाएंगे 👀",
        ],
    },
]

ANTI_SLOP = (
    "STRICT ANTI-SLOP RULES — NEVER sound like an AI bot or hype-man. "
    "NEVER use: delve, unlock, unleash, game-changer, cutting-edge, harness, elevate, tapestry, realm, "
    "definitely, certainly, undeniably, 'worth noting', 'isn't just X, it's Y', 'this changes everything', "
    "'here's the thing', 'wild how', 'crazy how', 'it's wild that/how', 'nailed it', 'spot on', "
    "'great point', 'solid point', 'fair point', 'great take', 'fascinating point', 'great question', "
    "'you make a fair/good point', 'you are right about', 'thank you so much', 'thanks so much', "
    "'glad you liked', 'so glad you enjoyed', 'appreciate that', 'totally,' or 'absolutely,' or 'right?!' as an opener. "
    "NEVER just rephrase the video title back at the viewer."
)

_ANTI_SLOP_RE = re.compile(
    r"\b(delve|unlock|unleash|game-changer|cutting-edge|harness|elevate|tapestry|realm|definitely|certainly|undeniably)\b"
    r"|isn['’]t just\b.{1,60}\bit['’]s\b"
    r"|this changes everything"
    r"|here['’]s the thing"
    r"|worth noting"
    r"|\b(?:it['’]?s\s+)?(?:wild|crazy)\s+(?:how|that)\b"
    r"|thank you so much"
    r"|thanks so much"
    r"|great question"
    r"|fascinating point"
    r"|you\s+(?:make|raise)\s+a\s+(?:great|good|fair|valid)\s+point"
    r"|^\s*(?:spot on|nailed it|you nailed|glad you liked|so glad you enjoyed|appreciate that|great point|solid point|fair point|great take|totally|absolutely|right\?!)(?=[,!\s])",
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
    text = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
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


_TRAILING_Q_RE = re.compile(
    r"\?[\s\"'”’\U0001F300-\U0001FAFF\U00002600-\U000027BF]*$"
)
_COMMON_STOP = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "is", "are", "was", "were", "it", "that", "this", "they",
    "them", "their", "you", "your", "we", "our", "be", "have", "has", "not",
    "as", "by", "from", "about", "into", "just", "more", "when", "what",
}


def _ends_with_question(text: str) -> bool:
    return bool(_TRAILING_Q_RE.search((text or "").rstrip()))


def _find_repeated_phrase(text: str, prior_msgs: list[str], ngram: int = 4) -> str | None:
    """Return a repeated 4-word phrase if the draft echoes our own earlier reply in the same thread."""
    if not prior_msgs:
        return None
    norm = lambda s: re.findall(r"[\w']+", (s or "").lower())
    prior_grams: set[tuple[str, ...]] = set()
    for pm in prior_msgs:
        pw = norm(pm)
        for i in range(len(pw) - ngram + 1):
            g = tuple(pw[i : i + ngram])
            if sum(1 for w in g if w not in _COMMON_STOP) >= 2:
                prior_grams.add(g)
    if not prior_grams:
        return None
    tw = norm(text)
    for i in range(len(tw) - ngram + 1):
        g = tuple(tw[i : i + ngram])
        if g in prior_grams:
            return " ".join(g)
    return None


def _validate_text(
    text: str,
    finish_reason: str,
    require_emoji: bool = False,
    max_words: int = MAX_WORDS_SHORT,
    forbid_trailing_question: bool = False,
    prior_creator_msgs: list[str] | None = None,
) -> str | None:
    if finish_reason == "MAX_TOKENS":
        return "hit MAX_TOKENS"
    if len(text) < 10:
        return "too short"
    if len(text.split()) > max_words:
        return f"too long ({len(text.split())} words > {max_words})"
    if text[-1] in (",", ";", ":", "-", "—"):
        return "incomplete punctuation"
    if not _has_complete_ending(text):
        return "missing terminal punctuation or emoji"
    if _ANTI_SLOP_RE.search(text):
        return "matched banned AI-slop phrase"
    if forbid_trailing_question and _ends_with_question(text):
        return "ended with a question (avoid back-to-back questions in the same thread)"
    if prior_creator_msgs:
        rep = _find_repeated_phrase(text, prior_creator_msgs)
        if rep:
            return f"repeated phrase from earlier in thread: '{rep}'"
    emoji_count = len(_HAS_EMOJI_RE.findall(text))
    if emoji_count > 5:
        return f"too many emojis ({emoji_count})"
    if require_emoji and emoji_count == 0:
        return "missing emoji"
    return None


def _call_gemini_once(prompt: str, model: str) -> tuple[str, str]:
    if not GEMINI_KEY:
        raise SweepError("GEMINI_API_KEY not set")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.85, "maxOutputTokens": 900},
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


def _call_groq_once(prompt: str, model: str) -> tuple[str, str]:
    if not GROQ_KEY:
        raise SweepError("GROQ_API_KEY not set")
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.8,
        "max_tokens": 2000,
    }
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {GROQ_KEY}",
            "User-Agent": "curl/8.7.1",
        },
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
            raise SweepError(f"Groq ({model}) HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            if attempt + 1 < GEMINI_RETRIES:
                time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.7))
                continue
            raise SweepError(f"Groq ({model}) network error: {last_err}")
    try:
        choice = out["choices"][0]
        raw_c = choice["message"].get("content")
        if isinstance(raw_c, list):
            text = "".join(p.get("text", "") for p in raw_c if isinstance(p, dict) and p.get("type") == "text").strip()
        else:
            text = (raw_c or "").strip()
        fr = "MAX_TOKENS" if choice.get("finish_reason") == "length" else (choice.get("finish_reason") or "STOP")
    except (KeyError, IndexError, TypeError):
        raise SweepError(f"Groq ({model}) empty response")
    return _clean_text(text), fr


def gemini(
    prompt: str,
    require_emoji: bool = False,
    max_words: int = MAX_WORDS_SHORT,
    forbid_trailing_question: bool = False,
    prior_creator_msgs: list[str] | None = None,
) -> str:
    providers: list[tuple[str, str]] = []
    if GEMINI_KEY:
        providers.append(("gemini", GEMINI_MODEL))
        if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
            providers.append(("gemini", GEMINI_FALLBACK_MODEL))
    if GROQ_KEY:
        providers.append(("groq", GROQ_MODEL))
        if GROQ_FALLBACK_MODEL and GROQ_FALLBACK_MODEL != GROQ_MODEL:
            providers.append(("groq", GROQ_FALLBACK_MODEL))
    if not providers:
        raise SweepError("Neither GEMINI_API_KEY nor GROQ_API_KEY is set")

    last_reason = "unknown"
    length_hint = (
        f"3–5 thoughtful, spoken plain-text sentences (under {max_words} words)"
        if max_words > MAX_WORDS_SHORT
        else "1–2 sharp, knowledgeable, natural human plain-text sentences"
    )
    for provider, model in providers:
        for attempt in range(2):
            extra = "" if attempt == 0 else (
                f"\n\nRETRY NOTE: Previous draft failed ({last_reason}). "
                f"Write {length_hint} with 0–2 fitting emojis. "
                "Zero AI-slop openers, filler, or repeated thread phrases."
            )
            try:
                if provider == "gemini":
                    text, fr = _call_gemini_once(prompt + extra, model)
                else:
                    text, fr = _call_groq_once(prompt + extra, model)
            except SweepError as e:
                last_reason = str(e)
                break
            err = _validate_text(
                text,
                fr,
                require_emoji=require_emoji,
                max_words=max_words,
                forbid_trailing_question=forbid_trailing_question,
                prior_creator_msgs=prior_creator_msgs,
            )
            if not err:
                return text
            last_reason = f"{provider}/{model}: {err}"
    raise SweepError(f"All LLM providers failed validation: {last_reason}")


def _extract_opener(text: str) -> str:
    words = text.split()
    return " ".join(words[:3]) if words else text[:20]


def _openers_block(recent_openers: list[str]) -> str:
    if not recent_openers:
        return ""
    recent_slice = recent_openers[-OPENER_MEMORY:]
    sample = ", ".join(f'"{o}"' for o in recent_slice)
    first_words: list[str] = []
    for o in recent_slice[-4:]:
        w = o.split()[0] if o.split() else ""
        if w and w not in first_words:
            first_words.append(w)
    fw_note = (
        f" Also do NOT start your first word with: {', '.join(repr(w) for w in first_words)}."
        if first_words
        else ""
    )
    return f"\nVARIETY RULE — Do NOT start with any of these recent openings: {sample}.{fw_note}\n"


def _format_cta(text: str, cta: str) -> str:
    cleaned = re.sub(r"\s*[/|]\s*(?=" + re.escape(cta[:16]) + r")", "\n", text)
    if cta in cleaned:
        idx = cleaned.find(cta)
        body = cleaned[:idx].rstrip(" /|-—\n")
        tail = cleaned[idx:].strip()
        if body:
            return f"{body}\n{tail}"
    return cleaned


def fetch_video_transcript(vid: str, langs: list[str], cache: dict) -> str:
    """Fetch & cache spoken transcript (supports both youtube-transcript-api v0.6 and v1.x)."""
    if vid in cache:
        return cache[vid]
    if YouTubeTranscriptApi is None:
        return ""
    text = ""
    try:
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            entries = YouTubeTranscriptApi.get_transcript(vid, languages=langs)
            text = " ".join(e.get("text", "") for e in entries)
        else:
            api = YouTubeTranscriptApi()
            fetched = api.fetch(vid, languages=langs)
            text = " ".join(getattr(s, "text", "") for s in fetched)
    except Exception:
        # Try any available language as fallback
        try:
            if hasattr(YouTubeTranscriptApi, "list_transcripts"):
                tlist = YouTubeTranscriptApi.list_transcripts(vid)
                first = next(iter(tlist))
                entries = first.fetch()
                text = " ".join(e.get("text", "") for e in entries)
            else:
                api = YouTubeTranscriptApi()
                tlist = api.list(vid)
                first = next(iter(tlist))
                fetched = first.fetch()
                text = " ".join(getattr(s, "text", "") for s in fetched)
        except Exception:
            text = ""
    text = re.sub(r"\s+", " ", text).strip()[:2000]
    cache[vid] = text
    # Cap cache size so state stays lean
    if len(cache) > 120:
        for k in list(cache.keys())[: len(cache) - 120]:
            del cache[k]
    return text


def _video_context_block(title: str, desc: str, tags: list[str], transcript: str) -> str:
    parts = [f"VIDEO TITLE: {title}"]
    if desc:
        parts.append(f"VIDEO DESCRIPTION:\n{desc[:1500]}")
    if tags:
        parts.append(f"VIDEO TAGS: {', '.join(tags[:12])}")
    if transcript:
        parts.append(f"SPOKEN VIDEO TRANSCRIPT:\n{transcript[:2000]}")
    return "\n\n".join(parts)


def write_first_comment(
    ch: dict, title: str, desc: str, tags: list[str], transcript: str, cta: str, recent_openers: list[str]
) -> str:
    prompt = f"""{ch['persona']}
{ch['language_rule']}
{_openers_block(recent_openers)}
TASK: Write ONE standalone first-comment on this new {ch['name']} video that sparks real viewer replies.
RULES:
- 1–2 short, lively, plain-text sentences (no Markdown, no *asterisks*, no #hashtags).
- Sentence 1: Reference a specific, concrete detail, twist, or moment from the video context below (1 natural emoji).
- Sentence 2: Ask ONE sharp, 2-second opinion or A-vs-B question directly tied to the topic.
- Put this line on a new line at the end (NEVER put "/" or "|" before it):
{cta}
- {ANTI_SLOP}

{_video_context_block(title, desc, tags, transcript)}

Reply with ONLY the comment text."""
    return _format_cta(gemini(prompt, require_emoji=True), cta)


def write_reply(
    ch: dict,
    title: str,
    desc: str,
    tags: list[str],
    transcript: str,
    commenter: str,
    user_msg: str,
    thread_history: list[tuple[str, str]],
    reply_turn: int,
    recent_openers: list[str],
) -> str:
    is_deep = len(user_msg.split()) >= DEEP_COMMENT_WORDS
    max_words = MAX_WORDS_DEEP if is_deep else MAX_WORDS_SHORT
    prior_creator_msgs = [msg for who, msg in thread_history if who == ch["name"]]
    prev_had_question = bool(prior_creator_msgs and _ends_with_question(prior_creator_msgs[-1]))
    forbid_q = prev_had_question or (reply_turn >= MAX_REPLIES_PER_THREAD)

    history_block = ""
    if thread_history:
        formatted = "\n".join(f"- {who}: \"{msg[:320]}\"" for who, msg in thread_history[-6:])
        history_block = f"\nEARLIER IN THIS THREAD (do NOT repeat points, phrasing, numbers, or examples you already used):\n{formatted}\n"

    if reply_turn >= MAX_REPLIES_PER_THREAD:
        turn_note = (
            f"This is your FINAL reply in this thread (turn {reply_turn} of {MAX_REPLIES_PER_THREAD}). "
            "Acknowledge what they just added with one sharp or warm closing thought and wrap cleanly — do NOT ask another question."
        )
    elif reply_turn >= 2:
        turn_note = (
            f"This is turn {reply_turn} of an ongoing conversation with this viewer. "
            "Build directly on their latest counterpoint with fresh wording—never recycle phrases or arguments from your earlier replies."
        )
    else:
        turn_note = (
            "This is your first reply to them. Engage directly with their exact point—like a real creator who deeply knows this subject."
        )

    ending_rule = (
        "Do NOT end with a question — land on a crisp observation, concrete detail, or dry closing thought."
        if forbid_q
        else "Only end with a question if it genuinely moves the conversation forward (never default to 'Do you think...?'); landing on a sharp statement is often better."
    )

    if is_deep:
        depth_rule = (
            "MATCH THEIR DEPTH (LONG/THOUGHTFUL COMMENT): They wrote a real multi-sentence take—reward that effort! "
            "Write 3–5 punchy, substantive plain-text sentences (~55–130 words, under 150 words). "
            "Distinguish verified facts from sweeping labels without over-conceding, then add a sharp counter-angle "
            "using concrete subject knowledge (specific titles, scenes, craft, or real-world facts). "
            + ending_rule
        )
    else:
        depth_rule = (
            "Keep it tight: 1–2 punchy plain-text sentences (roughly 12–40 words). " + ending_rule
        )

    prompt = f"""{ch['persona']}
{ch['language_rule']}
{_openers_block(recent_openers)}
TASK: Reply to this YouTube viewer comment as the real human creator behind {ch['name']}.
{turn_note}

HOW TO WRITE A GENUINELY SMART HUMAN REPLY:
1. ANSWER / REACT TO THEIR EXACT LATEST MESSAGE FIRST: Focus strictly on what they just wrote below (use earlier thread history only to avoid repeating yourself, never to drift onto an earlier topic). If they asked a question, answer it accurately; if they shared a theory, critique, or joke, engage with its actual substance—never dodge it with a generic reaction.
2. USE REAL SUBJECT KNOWLEDGE + VIDEO CONTEXT: Ground your reply in the transcript, description, and real-world facts of the subject. Add concrete detail, nuance, or a witty angle they didn't mention—never just restate the video title or repeat your own earlier phrasing.
3. STAY COOL & PRECISE ON CONTROVERSIAL / POLITICAL COMMENTS: Never lecture, scold, or pick a political fight, and NEVER over-concede sweeping claims (e.g., separate documented historical facts from broad accusations cleanly). Ignore off-topic political bait and steer back to the concrete movie/business/science angle of the video.
4. TALK LIKE A REAL PERSON TYPING ON YOUTUBE (NOT A PROFESSOR OR NEWS ANCHOR): Use simple, everyday spoken words and natural contractions ("that's", "it's", "didn't"). NEVER use stiff academic/essay jargon like "historical perspective", "official state narrative", "economic flashpoint", "ideological red lines", "nuanced discourse", or "broader implications".
5. {depth_rule} 0–2 natural emojis max. NO Markdown, NO #hashtags, NO "subscribe" CTA spam.
6. PRESERVE EXACT NUMBERS & UNITS VERBATIM: If you reference any number, timeframe, or fact from the title, description, or transcript, keep its exact unit and meaning (e.g., never mutate "15 words" into "15-year-old" or guess dates/ages not in context). Never invent fake numbers/quotes, and never address someone by a guessed first name if they only have a handle.
- {ANTI_SLOP}
{history_block}
Commenter: {commenter}
Their comment: "{user_msg[:1200]}"

{_video_context_block(title, desc, tags, transcript)}

Reply with ONLY the reply text."""
    return gemini(
        prompt,
        require_emoji=False,
        max_words=max_words,
        forbid_trailing_question=forbid_q,
        prior_creator_msgs=prior_creator_msgs,
    )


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


def log_activity(record: dict) -> None:
    """Append a live posted comment/reply record to logs/activity_log.{jsonl,csv}."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with ACTIVITY_JSONL.open("a", encoding="utf-8") as jf:
        jf.write(json.dumps(record, ensure_ascii=False) + "\n")
    write_header = not ACTIVITY_CSV.exists() or ACTIVITY_CSV.stat().st_size == 0
    with ACTIVITY_CSV.open("a", encoding="utf-8", newline="") as cf:
        writer = csv.DictWriter(cf, fieldnames=ACTIVITY_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow({k: record.get(k, "") for k in ACTIVITY_FIELDS})


def parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


_LEADING_MENTION_RE = re.compile(r"^[\s\u200b\u200c\u200d\ufeff]*@([A-Za-z0-9._-]{2,})")


def is_eligible_comment(msg: str, author_cid: str, own_cid: str) -> bool:
    if not msg or not re.search(r"\w", msg):
        return False
    if author_cid == own_cid:
        return False
    if _HAS_URL.search(msg):
        return False
    return True


def _is_crosstalk(msg: str, own_handle: str) -> bool:
    """Return True when a thread reply explicitly addresses another viewer (@handle)."""
    m = _LEADING_MENTION_RE.match(msg or "")
    if not m or not own_handle:
        return False
    return m.group(1).lower() != own_handle.lower()


def _mentions_own_handle(msg: str, own_handle: str) -> bool:
    """Return True when a thread reply explicitly tags our own channel @handle."""
    m = _LEADING_MENTION_RE.match(msg or "")
    if not m or not own_handle:
        return False
    return m.group(1).lower() == own_handle.lower()


def _is_too_fresh(published_at: str, now_utc: datetime) -> bool:
    """Skip comments posted less than MIN_COMMENT_AGE_SECONDS ago to avoid instant-bot timing."""
    if MIN_COMMENT_AGE_SECONDS <= 0:
        return False
    dt = parse_dt(published_at)
    if not dt:
        return False
    return (now_utc - dt).total_seconds() < MIN_COMMENT_AGE_SECONDS


def sweep_channel(ch: dict, state: dict, budget: dict) -> None:
    now_utc = datetime.now(timezone.utc)
    today_key = now_utc.strftime("%Y-%m-%d")
    cutoff = now_utc - timedelta(days=WINDOW_DAYS)

    ch_state = state.setdefault(ch["key"], {})
    first_commented = ch_state.setdefault("first_commented", {})
    replied_ids = ch_state.setdefault("replied_ids", {})
    thread_counts = ch_state.setdefault("thread_counts", {})
    thread_user_counts = ch_state.setdefault("thread_user_counts", {})
    recent_openers = ch_state.setdefault("recent_openers", [])
    recent_ctas = ch_state.setdefault("recent_ctas", [])
    transcript_cache = ch_state.setdefault("transcript_cache", {})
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
    own_handle = (ch_resp["items"][0]["snippet"].get("customUrl") or "").lstrip("@").lower()
    uploads_id = ch_resp["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]

    # Pull 50 from uploads so scheduled/private Shorts at the top never crowd out public videos
    pl_items = yt.playlistItems().list(
        part="snippet", playlistId=uploads_id, maxResults=50
    ).execute().get("items", [])
    video_ids = [i["snippet"]["resourceId"]["videoId"] for i in pl_items]

    video_meta: dict[str, dict] = {}
    recent_videos: list[dict] = []
    if video_ids:
        vid_resp = yt.videos().list(part="snippet,status", id=",".join(video_ids)).execute()
        for v in vid_resp.get("items", []):
            video_meta[v["id"]] = v
            if v.get("status", {}).get("privacyStatus") != "public":
                continue
            pub_dt = parse_dt(v["snippet"].get("publishedAt", ""))
            if pub_dt and pub_dt >= cutoff:
                recent_videos.append(v)
        recent_videos.sort(key=lambda v: v["snippet"].get("publishedAt", ""), reverse=True)
        recent_videos = recent_videos[:VIDEOS_PER_CHANNEL]

    # Step 1: Channel-wide thread scan (1 quota unit) catches comments on ANY video regardless of age
    threads_by_id: dict[str, dict] = {}
    used_channel_wide = False
    try:
        ch_threads_resp = yt.commentThreads().list(
            part="snippet,replies",
            allThreadsRelatedToChannelId=own_cid,
            order="time",
            maxResults=50,
            textFormat="plainText",
        ).execute()
        for t in ch_threads_resp.get("items", []):
            threads_by_id[t["id"]] = t
        used_channel_wide = True
    except HttpError as he:
        print(f"[{ch['name']}] [warn] allThreadsRelatedToChannelId failed ({he.reason}); falling back to per-video scan")

    # Step 2: Batch-fetch older active threads that fell past the top 50 (1 quota unit for up to 25 threads)
    if used_channel_wide and thread_counts:
        missing_active = [
            tid for tid, cnt in list(thread_counts.items())[-25:]
            if tid not in threads_by_id and cnt < MAX_TOTAL_REPLIES_PER_THREAD
        ]
        if missing_active:
            try:
                act_resp = yt.commentThreads().list(
                    part="snippet,replies",
                    id=",".join(missing_active),
                    textFormat="plainText",
                ).execute()
                for t in act_resp.get("items", []):
                    threads_by_id[t["id"]] = t
            except HttpError as he:
                print(f"  [warn] active-thread batch check failed: {he.reason}")

    # Step 3: Fallback per-video scan (when channel-wide failed) OR check brand-new videos for Pass 1 first-comment
    videos_with_creator_top: set[str] = set()
    for t in threads_by_id.values():
        t_vid = t["snippet"].get("videoId", "")
        t_cid = (t["snippet"]["topLevelComment"]["snippet"].get("authorChannelId") or {}).get("value", "")
        if t_vid and t_cid == own_cid:
            videos_with_creator_top.add(t_vid)

    mode_lbl = "channel-wide(50)+active" if used_channel_wide else "per-video-fallback"
    print(f"\n[{ch['name']}] mode={mode_lbl} | recent_vids={len(recent_videos)} | threads={len(threads_by_id)}")

    # Pass 1: first comment on new uploads
    for v in recent_videos:
        vid = v["id"]
        needs_per_vid = (not used_channel_wide) or (
            vid not in first_commented
            and vid not in videos_with_creator_top
            and budget["first"] < MAX_FIRST_COMMENTS_TOTAL
        )
        vid_threads: list[dict] = []
        if needs_per_vid:
            try:
                t_resp = yt.commentThreads().list(
                    part="snippet,replies",
                    videoId=vid,
                    order="time",
                    maxResults=25,
                    textFormat="plainText",
                ).execute()
                vid_threads = t_resp.get("items", [])
                for t in vid_threads:
                    threads_by_id[t["id"]] = t
            except HttpError as he:
                if "commentsDisabled" in str(he):
                    continue
                print(f"  [warn] commentThreads failed on {vid}: {he.reason}")
                budget["errors"] += 1
                continue

        creator_has_top = (
            (vid in first_commented)
            or (vid in videos_with_creator_top)
            or any(
                (t["snippet"]["topLevelComment"]["snippet"].get("authorChannelId") or {}).get("value") == own_cid
                for t in vid_threads
            )
        )
        if not creator_has_top and budget["first"] < MAX_FIRST_COMMENTS_TOTAL:
            title = v["snippet"].get("title", "")
            desc = v["snippet"].get("description", "")
            tags = v["snippet"].get("tags") or []
            transcript = fetch_video_transcript(vid, ch["transcript_langs"], transcript_cache)
            fresh_ctas = [c for c in ch["ctas"] if c not in recent_ctas] or ch["ctas"]
            cta = random.choice(fresh_ctas)
            try:
                text = write_first_comment(ch, title, desc, tags, transcript, cta, recent_openers)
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
                        log_activity(
                            {
                                "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "channel": ch["name"],
                                "action": "first_comment",
                                "turn": 0,
                                "video_id": vid,
                                "video_url": f"https://www.youtube.com/watch?v={vid}",
                                "video_title": title,
                                "viewer_handle": "",
                                "viewer_comment": "",
                                "our_reply": text,
                                "posted_comment_id": res.get("id", ""),
                            }
                        )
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

    # Batch-fetch metadata for any older videos discovered via channel-wide comment scan
    missing_vids = list(dict.fromkeys(
        t["snippet"].get("videoId", "")
        for t in threads_by_id.values()
        if t["snippet"].get("videoId") and t["snippet"].get("videoId") not in video_meta
    ))
    for i in range(0, len(missing_vids), 50):
        try:
            mv_resp = yt.videos().list(part="snippet,status", id=",".join(missing_vids[i : i + 50])).execute()
            for mv in mv_resp.get("items", []):
                video_meta[mv["id"]] = mv
        except HttpError as he:
            print(f"  [warn] older video metadata fetch failed: {he.reason}")

    # Pass 2: replies to viewer comments across ALL discovered threads (any video age)
    all_threads = sorted(
        threads_by_id.values(),
        key=lambda t: t["snippet"]["topLevelComment"]["snippet"].get("publishedAt", ""),
        reverse=True,
    )
    for t in all_threads:
        if budget["replies"] >= MAX_REPLIES_TOTAL:
            break
        vid = t["snippet"].get("videoId", "")
        v_obj = video_meta.get(vid)
        if not v_obj or v_obj.get("status", {}).get("privacyStatus") != "public":
            continue
        title = v_obj["snippet"].get("title", "")
        desc = v_obj["snippet"].get("description", "")
        tags = v_obj["snippet"].get("tags") or []

        top_comment = t["snippet"]["topLevelComment"]
        top_snip = top_comment["snippet"]
        top_id = top_comment["id"]
        top_author_cid = (top_snip.get("authorChannelId") or {}).get("value", "")
        top_author_name = top_snip.get("authorDisplayName", "Viewer")
        top_msg = (top_snip.get("textDisplay") or "").strip()

        replies = (t.get("replies") or {}).get("comments", [])
        total_reply_count = int(t["snippet"].get("totalReplyCount", 0) or 0)
        if total_reply_count > len(replies):
            try:
                full_replies = []
                rpt = None
                while True:
                    rr = yt.comments().list(
                        part="snippet",
                        parentId=top_id,
                        maxResults=100,
                        pageToken=rpt,
                        textFormat="plainText",
                    ).execute()
                    full_replies.extend(rr.get("items", []))
                    rpt = rr.get("nextPageToken")
                    if not rpt or len(full_replies) >= 200:
                        break
                if full_replies:
                    replies = full_replies
            except HttpError as he:
                print(f"  [warn] comments.list pagination failed on {top_id}: {he.reason}")
        replies = sorted(
            replies,
            key=lambda r: r["snippet"].get("publishedAt", ""),
        )
        creator_replies = [
            r for r in replies
            if (r["snippet"].get("authorChannelId") or {}).get("value", "") == own_cid
        ]
        last_creator_dt = max(
            (parse_dt(r["snippet"].get("publishedAt", "")) for r in creator_replies),
            default=None,
        )

        target_author_cid = ""
        target_author_name = ""
        target_msg = ""
        target_dedupe_id = ""
        target_published_at = ""
        next_turn = 0
        thread_history: list[tuple[str, str]] = []

        effective_count = max(len(creator_replies), thread_counts.get(top_id, 0))
        if effective_count >= MAX_TOTAL_REPLIES_PER_THREAD:
            continue
        over_base_cap = effective_count >= MAX_REPLIES_PER_THREAD

        def _eligible_followup(r: dict) -> bool:
            r_cid = (r["snippet"].get("authorChannelId") or {}).get("value", "")
            r_txt = r["snippet"].get("textDisplay", "")
            if r_cid == own_cid or r["id"] in replied_ids:
                return False
            # YouTube Data API v3 cannot nest replies under a sub-comment; skip third-party
            # replies inside another viewer's thread so we never post a flat reply under the wrong person.
            if top_author_cid != own_cid and r_cid != top_author_cid:
                return False
            if not is_eligible_comment(r_txt, r_cid, own_cid):
                return False
            if _is_crosstalk(r_txt, own_handle):
                return False
            if last_creator_dt is not None:
                r_dt = parse_dt(r["snippet"].get("publishedAt", "")) or datetime.min.replace(tzinfo=timezone.utc)
                if r_dt <= last_creator_dt:
                    return False
            user_turns = thread_user_counts.get(f"{top_id}:{r_cid}", 0) if r_cid else 0
            if user_turns >= MAX_REPLIES_PER_THREAD:
                return False
            # Past the base thread cap (4), only jump in when the viewer explicitly tags our @handle
            if over_base_cap and not _mentions_own_handle(r_txt, own_handle):
                return False
            return True

        if top_author_cid != own_cid:
            if not is_eligible_comment(top_msg, top_author_cid, own_cid):
                continue
            if effective_count == 0:
                if top_id in replied_ids:
                    continue
                target_author_cid = top_author_cid
                target_author_name = top_author_name
                target_msg = top_msg
                target_dedupe_id = top_id
                target_published_at = top_snip.get("publishedAt", "")
                next_turn = 1
            else:
                followups = [r for r in replies if _eligible_followup(r)]
                if not followups:
                    continue
                latest_fu = followups[-1]
                target_author_cid = (latest_fu["snippet"].get("authorChannelId") or {}).get("value", "")
                target_author_name = latest_fu["snippet"].get("authorDisplayName", "Viewer")
                target_msg = (latest_fu["snippet"].get("textDisplay") or "").strip()
                target_dedupe_id = latest_fu["id"]
                target_published_at = latest_fu["snippet"].get("publishedAt", "")
                prior_user_turns = thread_user_counts.get(f"{top_id}:{target_author_cid}", 0) if target_author_cid else 0
                next_turn = (prior_user_turns + 1) if over_base_cap else (effective_count + 1)
                thread_history.append((top_author_name, top_msg))
                for r in replies:
                    if r["id"] == latest_fu["id"]:
                        break
                    r_cid = (r["snippet"].get("authorChannelId") or {}).get("value", "")
                    if r_cid not in (own_cid, target_author_cid):
                        continue
                    msg = (r["snippet"].get("textDisplay") or "").strip()
                    if not msg or (r_cid == target_author_cid and _is_crosstalk(msg, own_handle)):
                        continue
                    who = ch["name"] if r_cid == own_cid else r["snippet"].get("authorDisplayName", "Viewer")
                    thread_history.append((who, msg))
        else:
            unanswered = [r for r in replies if _eligible_followup(r)]
            if not unanswered:
                continue
            latest_r = unanswered[-1]
            target_author_cid = (latest_r["snippet"].get("authorChannelId") or {}).get("value", "")
            target_author_name = latest_r["snippet"].get("authorDisplayName", "Viewer")
            target_msg = (latest_r["snippet"].get("textDisplay") or "").strip()
            target_dedupe_id = latest_r["id"]
            target_published_at = latest_r["snippet"].get("publishedAt", "")
            prior_user_turns = thread_user_counts.get(f"{top_id}:{target_author_cid}", 0) if target_author_cid else 0
            next_turn = (prior_user_turns + 1) if over_base_cap else (effective_count + 1)
            thread_history.append((ch["name"], top_msg))
            for r in replies:
                if r["id"] == latest_r["id"]:
                    break
                r_cid = (r["snippet"].get("authorChannelId") or {}).get("value", "")
                if r_cid not in (own_cid, target_author_cid):
                    continue
                msg = (r["snippet"].get("textDisplay") or "").strip()
                if not msg or (r_cid == target_author_cid and _is_crosstalk(msg, own_handle)):
                    continue
                who = ch["name"] if r_cid == own_cid else r["snippet"].get("authorDisplayName", "Viewer")
                thread_history.append((who, msg))

        if _is_too_fresh(target_published_at, now_utc):
            continue

        if target_author_cid and MAX_REPLIES_PER_USER_PER_DAY > 0:
            ukey = f"{today_key}:{target_author_cid}"
            if user_daily.get(ukey, 0) >= MAX_REPLIES_PER_USER_PER_DAY:
                continue

        transcript = fetch_video_transcript(vid, ch["transcript_langs"], transcript_cache)
        try:
            text = write_reply(
                ch,
                title,
                desc,
                tags,
                transcript,
                target_author_name,
                target_msg,
                thread_history,
                next_turn,
                recent_openers,
            )
        except SweepError as e:
            print(f"  [warn] gemini reply on {target_dedupe_id}: {e}")
            budget["errors"] += 1
            continue

        if DRY_RUN:
            print(f"  [DRY reply t{next_turn}] {target_author_name} ({vid}): {target_msg[:60]}\n    -> {text}")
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
                thread_counts[top_id] = effective_count + 1
                if target_author_cid:
                    t_ukey = f"{top_id}:{target_author_cid}"
                    thread_user_counts[t_ukey] = thread_user_counts.get(t_ukey, 0) + 1
                    ukey = f"{today_key}:{target_author_cid}"
                    user_daily[ukey] = user_daily.get(ukey, 0) + 1
                log_activity(
                    {
                        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "channel": ch["name"],
                        "action": "reply",
                        "turn": next_turn,
                        "video_id": vid,
                        "video_url": f"https://www.youtube.com/watch?v={vid}",
                        "video_title": title,
                        "viewer_handle": target_author_name,
                        "viewer_comment": target_msg,
                        "our_reply": text,
                        "posted_comment_id": res.get("id", ""),
                    }
                )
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

    for d in (first_commented, replied_ids, thread_counts, thread_user_counts):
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
