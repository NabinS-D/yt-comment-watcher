#!/usr/bin/env python3
"""Comment watcher for 4 YouTube channels. Runs on GitHub Actions, started by cron-job.org.

This file talks to YouTube: finds new comments, decides who is next, posts, remembers.
brain.py does the thinking: understands the comment, writes 3 drafts, throws out bad ones, picks the best or stays silent.

What it does in every run:
1. One first comment on a new video that has none from the channel yet.
2. Answers to viewer comments, in the mood and language of the viewer.
3. Learns: replies that Nabin wrote or edited himself on YouTube become examples for the next answers (logs/voice_examples.json).
4. Leaves some comments for Nabin ("is this a bot?", legal, business, people in trouble): logs/needs_you.csv
Secrets come from environment variables. Memory is state/yt_watcher_state.json (GitHub cache).
"""

import base64
import csv
import hashlib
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

import brain
from brain import NoReply

try:
    from youtube_transcript_api import YouTubeTranscriptApi
except Exception:
    YouTubeTranscriptApi = None

# These write, in this order, each with its own free limit: GEMINI_MODEL, GEMINI_SECOND_MODEL, GROQ_MODEL.
# The light one only checks: its own answers were too weak.
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-3.6-flash"
GEMINI_SECOND_MODEL = os.environ.get("GEMINI_SECOND_MODEL", "").strip() or "gemini-3.8-flash"
GEMINI_CHECK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "").strip() or "gemini-3.5-flash-lite"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"
GROQ_FALLBACK_MODEL = os.environ.get("GROQ_FALLBACK_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"

WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "14") or "14")
VIDEOS_PER_CHANNEL = int(os.environ.get("VIDEOS_PER_CHANNEL", "15") or "15")
MAX_FIRST_COMMENTS_TOTAL = int(os.environ.get("MAX_FIRST_COMMENTS", "4") or "4")
MAX_REPLIES_TOTAL = int(os.environ.get("MAX_REPLIES", "12") or "12")
MAX_REPLIES_PER_THREAD = int(os.environ.get("MAX_REPLIES_PER_THREAD", "3") or "3")
MAX_TOTAL_REPLIES_PER_THREAD = int(os.environ.get("MAX_TOTAL_REPLIES_PER_THREAD", "6") or "6")
MAX_REPLIES_PER_USER_PER_DAY = int(os.environ.get("MAX_REPLIES_PER_USER_PER_DAY", "4") or "4")
# A viewer gets the answer 6 to 40 minutes after writing, a different wait for every comment
MIN_WAIT_MINUTES = int(os.environ.get("MIN_WAIT_MINUTES", "6") or "6")
MAX_WAIT_MINUTES = int(os.environ.get("MAX_WAIT_MINUTES", "40") or "40")
MAX_TRIES_PER_COMMENT = 3
TRANSCRIPT_RETRY_HOURS = 6
OPENER_MEMORY = 8
REQUEST_TIMEOUT = 45
MAX_RUN_SECONDS = 10 * 60             # no new answers after this, the rest waits for the next run
_START = time.time()

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "yt_watcher_state.json"
LOG_DIR = Path(__file__).parent / "logs"
ACTIVITY_JSONL = LOG_DIR / "activity_log.jsonl"
ACTIVITY_CSV = LOG_DIR / "activity_log.csv"
NEEDS_YOU = LOG_DIR / "needs_you.csv"
VOICE = LOG_DIR / "voice_examples.json"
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
        "language_rule": "Write in simple, natural English.",
        "persona": (
            "It explains films, famous brands, money and the human body. We are film and science fans who read a lot "
            "before every video, and we like it when somebody sees it differently."
        ),
    },
    {
        "key": "soulbound_studio",
        "name": "Soulbound Studio",
        "env_var": "YT_TOKEN_SOULBOUND_STUDIO",
        "transcript_langs": ["en", "hi"],
        "language_rule": "Write in simple, warm English.",
        "persona": (
            "It tells our own story in block-style 3D animation: Aarav, his Maa and the Ash King. We love this story and "
            "the people who follow it. Never reveal what happens next, and never promise a date."
        ),
    },
    {
        "key": "renus_divine_diary",
        "name": "Renu's Divine Diary",
        "env_var": "YT_TOKEN_RENUS_DIVINE_DIARY",
        "transcript_langs": ["hi", "en"],
        "language_rule": "Write in simple, warm Hindi (Devanagari), the way people talk at home, not textbook Hindi.",
        "persona": (
            "It shares stories of the Ramayana, Hanuman ji, Kabir and bhakti. We speak warmly and with respect. Different regions "
            "tell these stories differently, and every version is welcome. If somebody greets with जय श्री राम, greet back the same way."
        ),
    },
    {
        "key": "simply_explained_3d",
        "name": "Simply Explained 3D",
        "env_var": "YT_TOKEN_SIMPLY_EXPLAINED_3D",
        "transcript_langs": ["hi", "en"],
        "language_rule": "Write in simple, curious Hindi (Devanagari), the way friends talk, not textbook Hindi.",
        "persona": "It shows in 3D how old temples, forts, bridges and machines really work. We are curious about how things are built.",
    },
]

_HAS_URL = re.compile(
    r"https?://|www\.|\b\w+\.(com|net|org|io|co|xyz|info|biz)/|\bt\.me/|\bwa\.me/",
    re.IGNORECASE,
)


class SweepError(Exception):
    pass


class Later(Exception):
    """All writing models are out of free requests. Comments wait, nothing weak is posted"""


def _gemini_url(model: str) -> str:
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


_RESTING: dict[str, str] = {}   # models that are out of quota or not answering, left alone for the rest of this run


def _post(name: str, req: urllib.request.Request, model: str) -> dict:
    """One request. Busy: one more try. Out of quota or too slow: this model rests for the whole run, so nobody waits for it again"""
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            info = e.read().decode("utf-8", "replace")
            if e.code == 429:
                _RESTING[model] = "daily limit reached" if "PerDay" in info else "limit reached"
                raise SweepError(f"{name} {model}: {_RESTING[model]}")
            if e.code in (500, 502, 503, 504) and attempt == 0:
                time.sleep(4)
                continue
            if e.code in (500, 502, 503, 504):
                _RESTING[model] = f"busy (HTTP {e.code})"
            raise SweepError(f"{name} {model}: HTTP {e.code}")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            _RESTING[model] = "no answer in time"
            raise SweepError(f"{name} {model}: {type(e).__name__}")
    raise SweepError(f"{name} {model}: no answer")


def _call_gemini_once(prompt: str, model: str, strict: bool) -> str:
    cfg = {"temperature": 0.1 if strict else 0.95, "maxOutputTokens": 8000, "responseMimeType": "application/json"}
    if model.startswith("gemini-3"):
        cfg["thinkingConfig"] = {"thinkingLevel": "low"}
    req = urllib.request.Request(
        f"{_gemini_url(model)}?key={urllib.parse.quote(GEMINI_KEY)}",
        data=json.dumps({"contents": [{"parts": [{"text": prompt}]}], "generationConfig": cfg}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    out = _post("Gemini", req, model)
    try:
        parts = out["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
    except (KeyError, IndexError, TypeError):
        raise SweepError(f"Gemini {model}: empty answer")


def _call_groq_once(prompt: str, model: str, strict: bool) -> str:
    if not GROQ_KEY:
        raise SweepError("GROQ_API_KEY not set")
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1 if strict else 0.9,
        "max_tokens": 2500,   # counts against the free limit per minute, so not more than needed
        "response_format": {"type": "json_object"},
    }
    if "gpt-oss" in model:
        body["reasoning_effort"] = "low"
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
    out = _post("Groq", req, model)
    try:
        choice = out["choices"][0]
        raw_c = choice["message"].get("content")
        if isinstance(raw_c, list):
            text = "".join(p.get("text", "") for p in raw_c if isinstance(p, dict) and p.get("type") == "text").strip()
        else:
            text = (raw_c or "").strip()
    except (KeyError, IndexError, TypeError):
        raise SweepError(f"Groq ({model}) empty response")
    return text


def ask(prompt: str, strict: bool = False) -> str:
    """One model call. strict = the second look, done by the other model first, so nobody marks his own homework"""
    writers = [(_call_gemini_once, m) for m in dict.fromkeys([GEMINI_MODEL, GEMINI_SECOND_MODEL]) if GEMINI_KEY]
    checkers = [(_call_gemini_once, GEMINI_CHECK_MODEL)] if GEMINI_KEY else []
    groq = [(_call_groq_once, m) for m in dict.fromkeys([GROQ_MODEL, GROQ_FALLBACK_MODEL]) if GROQ_KEY]
    chain = checkers + groq + writers if strict else writers + groq[:1]
    writers = writers + groq[:1]
    if not writers:
        raise SweepError("Neither GEMINI_API_KEY nor GROQ_API_KEY is set")
    last = ""
    for call, model in chain:
        if model in _RESTING:
            last = f"{model}: {_RESTING[model]}"
            continue
        t0 = time.time()
        try:
            text = call(prompt, model, strict)
            brain._json(text)
            print(f"  [{'check' if strict else 'write'}] {model} {time.time() - t0:.0f}s", flush=True)
            return text
        except (SweepError, ValueError) as e:
            last = str(e)
            print(f"  [{'check' if strict else 'write'}] {last} after {time.time() - t0:.0f}s, next model", flush=True)
    if not strict and all(m in _RESTING for _, m in writers):
        raise Later(last)
    raise SweepError(f"no model gave a usable answer ({last})")


def _extract_opener(text: str) -> str:
    return " ".join(text.split()[:3])


def _srt_entries(srt: str) -> list[tuple[float, str]]:
    out = []
    for h, m, s, body in re.findall(r"(\d+):(\d\d):(\d\d)[,.]\d+ --> [^\n]*\n(.*?)(?=\n\s*\n|\Z)", srt.replace("\r", ""), re.S):
        line = body.strip().replace("\n", " ")
        if line and (not out or out[-1][1] != line):
            out.append((int(h) * 3600 + int(m) * 60 + int(s), line))
    return out


def _captions_from_api(yt, vid: str, langs: list[str]) -> list[tuple[float, str]]:
    """Our own captions through the official API. Works on GitHub, where the other way is often blocked. About 250 quota units, once per video"""
    items = yt.captions().list(part="snippet", videoId=vid).execute().get("items", [])
    items = [i for i in items if i["snippet"].get("status", "serving") == "serving"]
    if not items:
        return []
    rank = lambda i: (next((k for k, l in enumerate(langs) if i["snippet"].get("language", "").startswith(l[:2])), 99), i["snippet"].get("trackKind") == "asr")
    raw = yt.captions().download(id=min(items, key=rank)["id"], tfmt="srt").execute()
    return _srt_entries(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw))


def video_transcript(yt, vid: str, langs: list[str], cache: dict) -> str:
    """The whole video as text with times. A miss is tried again after some hours, because captions come later than the video"""
    hit = cache.get(vid) or {}
    now = time.time()
    if hit.get("text") or now - hit.get("tried", 0) < TRANSCRIPT_RETRY_HOURS * 3600:
        return hit.get("text", "")
    entries: list[tuple[float, str]] = []
    if YouTubeTranscriptApi is not None:
        try:
            if hasattr(YouTubeTranscriptApi, "get_transcript"):
                entries = [(e["start"], e["text"]) for e in YouTubeTranscriptApi.get_transcript(vid, languages=langs)]
            else:
                entries = [(s.start, s.text) for s in YouTubeTranscriptApi().fetch(vid, languages=langs)]
        except Exception:
            entries = []
    if not entries:
        try:
            entries = _captions_from_api(yt, vid, langs)
        except Exception as e:
            print(f"  [info] no captions for {vid}: {type(e).__name__} {getattr(e, 'reason', '')}")
    cache.pop(vid, None)
    cache[vid] = {"text": brain.timed_text(entries)[:16000], "tried": now}
    for k in list(cache)[:-60]:
        del cache[k]
    return cache[vid]["text"]


def load_voice() -> dict:
    try:
        return json.loads(VOICE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def bot_replies() -> dict[str, str]:
    """comment id -> the text this script posted"""
    out = {}
    if ACTIVITY_JSONL.exists():
        for line in ACTIVITY_JSONL.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
                out[r["posted_comment_id"]] = r["our_reply"]
            except (ValueError, KeyError):
                continue
    return out


def learn_voice(ch: dict, threads: list[dict], own_cid: str, posted: dict[str, str], voice: dict) -> int:
    """Keeps the replies Nabin edited by hand. Only edits of replies from our log count, so old bot replies never become examples"""
    flat = lambda s: re.sub(r"\W+", "", s or "").lower()
    mine = voice.setdefault(ch["key"], [])
    known, new = {x["id"]: x for x in mine}, 0
    for t in threads:
        top = t["snippet"]["topLevelComment"]
        before = (top["snippet"].get("textDisplay") or "").strip()
        for r in sorted((t.get("replies") or {}).get("comments", []), key=lambda r: r["snippet"].get("publishedAt", "")):
            txt = (r["snippet"].get("textDisplay") or "").strip()
            if (r["snippet"].get("authorChannelId") or {}).get("value", "") != own_cid:
                before = txt
                continue
            was = posted.get(r["id"])
            if was is None or flat(was) == flat(txt) or not txt or (r["id"] in known and known[r["id"]]["you"] == txt):
                continue
            if r["id"] in known:
                mine.remove(known[r["id"]])
            mine.append({"id": r["id"], "viewer": before[:400], "you": txt[:400]})
            new += 1
    del mine[:-12]
    return new


def leave_for_nabin(ch: dict, vid: str, comment_id: str, why: str) -> None:
    """Only the link and the reason. This repo is public, so the comment itself is not copied"""
    print(f"  [FOR YOU] {ch['name']}: {why} https://www.youtube.com/watch?v={vid}&lc={comment_id}")
    if DRY_RUN:
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    fresh = not NEEDS_YOU.exists()
    with NEEDS_YOU.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if fresh:
            w.writerow(["time_utc", "channel", "why", "link"])
        w.writerow([datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), ch["name"], why, f"https://www.youtube.com/watch?v={vid}&lc={comment_id}"])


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


def _is_too_fresh(published_at: str, now_utc: datetime, comment_id: str = "") -> bool:
    """True until this comment's own waiting time is over"""
    dt = parse_dt(published_at)
    if not dt:
        return False
    span = max(0, MAX_WAIT_MINUTES - MIN_WAIT_MINUTES)
    wait = MIN_WAIT_MINUTES + (int(hashlib.md5(comment_id.encode()).hexdigest(), 16) % (span + 1))
    return (now_utc - dt).total_seconds() < wait * 60


def sweep_channel(ch: dict, state: dict, budget: dict, posted: dict, voice: dict) -> None:
    now_utc = datetime.now(timezone.utc)
    today_key = now_utc.strftime("%Y-%m-%d")
    cutoff = now_utc - timedelta(days=WINDOW_DAYS)

    ch_state = state.setdefault(ch["key"], {})
    first_commented = ch_state.setdefault("first_commented", {})
    replied_ids = ch_state.setdefault("replied_ids", {})
    thread_counts = ch_state.setdefault("thread_counts", {})
    thread_user_counts = ch_state.setdefault("thread_user_counts", {})
    recent_openers = ch_state.setdefault("recent_openers", [])
    recent_first = ch_state.setdefault("recent_first", [])
    invited = ch_state.setdefault("invited", {})          # viewers who were already asked to subscribe
    last_invite = ch_state.setdefault("last_invite", {})  # video -> the last answer there had an invitation
    tries = ch_state.setdefault("tries", {})
    transcript_cache = ch_state.setdefault("transcripts", {})
    for old in ("transcript_cache", "recent_ctas"):
        ch_state.pop(old, None)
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
    own_cids = state.setdefault("_own_cids", {})
    own_cids[ch["key"]] = own_cid
    family = set(own_cids.values())                       # our channels do not chat with each other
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

    if learned := learn_voice(ch, list(threads_by_id.values()), own_cid, posted, voice):
        print(f"[{ch['name']}] learned from {learned} of your own edits")
    own_voice = voice.get(ch["key"], [])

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
            if tries.get(vid, 0) >= MAX_TRIES_PER_COMMENT:
                continue
            transcript = video_transcript(yt, vid, ch["transcript_langs"], transcript_cache)
            try:
                text = brain.first_comment(ask, ch, title=title, desc=desc, transcript=transcript, recent=recent_first)
            except NoReply as e:
                tries[vid] = tries.get(vid, 0) + 1
                print(f"  [quiet] first comment on {vid}: {e}")
            except Later as e:
                print(f"  [later] first comment on {vid}: {e}")
            except SweepError as e:
                print(f"  [warn] first comment on {vid}: {e}")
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
                recent_first.append(text)
                del recent_first[:-4]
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
        if budget["replies"] >= MAX_REPLIES_TOTAL or time.time() - _START > MAX_RUN_SECONDS:
            break
        vid = t["snippet"].get("videoId", "")
        v_obj = video_meta.get(vid)
        if not v_obj or v_obj.get("status", {}).get("privacyStatus") != "public":
            continue
        title = v_obj["snippet"].get("title", "")
        desc = v_obj["snippet"].get("description", "")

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
            if r_cid in family or r["id"] in replied_ids:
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
            if top_author_cid in family or not is_eligible_comment(top_msg, top_author_cid, own_cid):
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

        if _is_too_fresh(target_published_at, now_utc, target_dedupe_id):
            continue

        if target_author_cid and MAX_REPLIES_PER_USER_PER_DAY > 0:
            ukey = f"{today_key}:{target_author_cid}"
            if user_daily.get(ukey, 0) >= MAX_REPLIES_PER_USER_PER_DAY:
                continue

        transcript = video_transcript(yt, vid, ch["transcript_langs"], transcript_cache)
        allow_sub = next_turn == 1 and target_author_cid not in invited and not last_invite.get(vid)
        try:
            ans = brain.reply(
                ask, ch, title=title, desc=desc, transcript=transcript, who=target_author_name, comment=target_msg,
                history=thread_history, allow_sub=allow_sub, last_turn=next_turn >= MAX_REPLIES_PER_THREAD,
                recent=recent_openers, own=own_voice,
            )
        except NoReply as e:
            tries[target_dedupe_id] = tries.get(target_dedupe_id, 0) + 1
            if e.kind == "owner":
                leave_for_nabin(ch, vid, target_dedupe_id, e.why)
            elif e.kind == "failed" and tries[target_dedupe_id] >= MAX_TRIES_PER_COMMENT:
                leave_for_nabin(ch, vid, target_dedupe_id, "no good answer found")
            else:
                print(f"  [quiet] {target_author_name}: {target_msg[:60]!r} {e}")
            if e.kind != "failed" or tries[target_dedupe_id] >= MAX_TRIES_PER_COMMENT:
                replied_ids[target_dedupe_id] = e.kind
            continue
        except Later as e:
            print(f"  [later] no free requests left right now ({e}). Comments wait for the next run")
            break
        except SweepError as e:
            print(f"  [warn] reply on {target_dedupe_id}: {e}")
            budget["errors"] += 1
            continue
        text = ans["text"]

        if DRY_RUN:
            print(f"  [DRY reply t{next_turn}] {target_author_name} ({vid}): {target_msg[:300]}\n    mood: {ans['mood']} | means: {ans['means']}\n    -> {text}")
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
                last_invite[vid] = ans["sub"]
                if ans["sub"] and target_author_cid:
                    invited[target_author_cid] = today_key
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

    for d in (first_commented, replied_ids, thread_counts, thread_user_counts, tries, invited, last_invite):
        if len(d) > 1500:
            for k in list(d.keys())[: len(d) - 1500]:
                del d[k]


def main() -> int:
    print(f"=== YT Comment Watcher | DRY_RUN={DRY_RUN} | write={GEMINI_MODEL}, {GEMINI_SECOND_MODEL} check={GEMINI_CHECK_MODEL} ===")
    state = load_state()
    budget = {"first": 0, "replies": 0, "errors": 0}
    posted, voice = bot_replies(), load_voice()
    before = json.dumps(voice, ensure_ascii=False)
    try:
        for ch in CHANNELS:
            try:
                sweep_channel(ch, state, budget, posted, voice)
            except Exception as e:
                print(f"[{ch['name']}] ERROR: {type(e).__name__}: {e}")
                budget["errors"] += 1
    finally:
        if not DRY_RUN:
            save_state(state)
            if json.dumps(voice, ensure_ascii=False) != before:
                LOG_DIR.mkdir(parents=True, exist_ok=True)
                VOICE.write_text(json.dumps(voice, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n=== SUMMARY === first: {budget['first']} | replies: {budget['replies']} | errors: {budget['errors']}")
    return 1 if budget["errors"] >= 4 else 0


if __name__ == "__main__":
    sys.exit(main())
