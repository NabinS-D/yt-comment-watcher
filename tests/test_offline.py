"""No internet, no keys, nothing is posted. python tests/test_offline.py"""
import json, os, sys, tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
os.environ.update(DRY_RUN="0", GEMINI_API_KEY="x")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import brain, watcher as w

OWN, now = "UC_me", datetime.now(timezone.utc)
ago = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
def snip(cid, who, txt, m): return {"authorChannelId": {"value": cid}, "authorDisplayName": who, "textDisplay": txt, "publishedAt": ago(m)}
def thread(i, cid, who, txt, m, reps=()): return {"id": i, "snippet": {"videoId": "vid1", "totalReplyCount": len(reps), "topLevelComment": {"id": i, "snippet": snip(cid, who, txt, m)}}, "replies": {"comments": list(reps)}}
def rep(i, cid, who, txt, m): return {"id": i, "snippet": snip(cid, who, txt, m)}
class R:
    def __init__(s, v): s.v = v
    def execute(s): return s.v
class YT:
    def __init__(s, threads): s.t, s.sent = threads, []
    def channels(s): return s
    def playlistItems(s): return type("P", (), {"list": lambda _, **k: R({"items": [{"snippet": {"resourceId": {"videoId": "vid1"}}}]})})()
    def videos(s): return type("V", (), {"list": lambda _, **k: R({"items": [{"id": "vid1", "status": {"privacyStatus": "public"}, "snippet": {"title": "Nolan vs Villeneuve", "description": "The Odyssey made $1.8 billion.", "publishedAt": ago(600)}}]})})()
    def list(s, **k): return R({"items": [{"id": OWN, "snippet": {"customUrl": "@me"}, "contentDetails": {"relatedPlaylists": {"uploads": "U"}}}]})
    def captions(s): return type("C", (), {"list": lambda _, **k: R({"items": [{"id": "c", "snippet": {"language": "en", "trackKind": "asr"}}]}), "download": lambda _, **k: R(b"1\n00:02:10,000 --> 00:02:14,000\nthe studio called Brosnan\n\n2\n00:02:15,000 --> 00:02:18,000\nand ended it\n")})()
    def commentThreads(s):
        y = s
        return type("T", (), {"list": lambda _, **k: R({"items": y.t}), "insert": lambda _, body, **k: (y.sent.append(("first", body["snippet"]["topLevelComment"]["snippet"]["textOriginal"])), R({"id": "new_first"}))[1]})()
    def comments(s):
        y = s
        return type("M", (), {"list": lambda _, **k: R({"items": []}), "insert": lambda _, body, **k: (y.sent.append((body["snippet"]["parentId"], body["snippet"]["textOriginal"])), R({"id": "new_" + body["snippet"]["parentId"]}))[1]})()

def run(threads, answer, state=None, log=""):
    d = Path(tempfile.mkdtemp()); w.LOG_DIR, w.ACTIVITY_JSONL, w.ACTIVITY_CSV, w.NEEDS_YOU, w.VOICE, w.STATE_DIR, w.STATE_FILE = d, d / "a.jsonl", d / "a.csv", d / "n.csv", d / "v.json", d, d / "s.json"
    w.ACTIVITY_JSONL.write_text(log); yt, prompts = YT(threads), []
    def ask(p, strict=False):
        prompts.append(p)
        return json.dumps({"checks": [], "best": 0}) if strict else json.dumps(answer(p))
    w.ask, w.build, w.load_credentials, w.YouTubeTranscriptApi = ask, lambda *a, **k: yt, lambda e: None, None
    w.time.sleep = lambda s: None
    st, b, v = state or {}, {"first": 0, "replies": 0, "errors": 0}, {}
    w.sweep_channel(w.CHANNELS[0], st, b, w.bot_replies(), v)
    return yt.sent, prompts, st, b, v, d
say = lambda *drafts, mood="neutral", action="reply": (lambda p: {"means": "x", "mood": mood, "action": action, "why": "w", "drafts": list(drafts)})
mine = thread("own", OWN, "@me", "Who wins?", 500)
ok = 0
def check(name, cond):
    global ok; print(("ok   " if cond else "FAIL ") + name); ok += not cond

s, p, st, b, v, d = run([mine, thread("a", "U1", "@v", "2:13 which actor?", 60)], say("Made $999 million, right?", "That's Brosnan, the studio had just called him."))
check("answers, and the invented number is thrown out", s == [("a", "That's Brosnan, the studio had just called him.")])
check("knows what is said at 2:13", "AROUND 2:13 THE VIDEO SAYS: the studio called Brosnan and ended it" in p[0])
s, p, *_ = run([mine, thread("a", "U1", "@v", "Nolan", 2)], say("Nice pick."))
check("waits before answering", not s and not p)
s, p, st, b, v, d = run([mine, thread("a", "U1", "@v", "are you a bot?", 60)], say("No!"))
check("bot question goes to Nabin, no model call", not s and not p and "bot" in (d / "n.csv").read_text())
s, *_ = run([mine, thread("a", "U1", "@v", "trash", 60)], say("", action="skip"))
check("stays silent when nothing to add", not s)
s, *_ = run([mine, thread("a", "UC_soul", "@Soulbound", "What happens next?", 60)], say("Soon!"), {"_own_cids": {"soul": "UC_soul"}})
check("never answers our own channels", not s)
s, _, st, *_ = run([mine, thread("a", "U1", "@v", "Not for me", 60)], say("Not quite, you missed the point.", "While editing this I saw it too.", "Spot on!"))
check("arguing, made-up stories and flattery are all refused", not s and st["nd_explains"]["tries"]["a"] == 1)
s, _, st, *_ = run([mine, thread("a", "U1", "@v", "Loved this one, learned a lot", 60), thread("c", "U2", "@z", "This was great, more please", 50)], say("So happy it was useful. More like this coming if you want to subscribe.", "Glad it was useful.", mood="happy"))
check("one invitation, not twice in a row", sum("subscribe" in x[1] for x in s) == 1 and len(s) == 2)
s, *_ = run([mine, thread("a", "U1", "@v", "Boring and too long honestly", 60)], say("Sorry it dragged. Subscribe for more!", "Fair, which part lost you?", mood="annoyed"))
check("no invitation to an annoyed viewer", s == [("a", "Fair, which part lost you?")])
log = json.dumps({"posted_comment_id": "r1", "our_reply": "Not quite, one relies on dialogue."}) + "\n"
s, p, st, b, v, d = run([mine, thread("x", "U3", "@m", "Apples and oranges.", 300, [rep("r1", OWN, "@me", "Fair enough, they really are different.", 290)]), thread("a", "U1", "@v", "Nolan for me", 60)], say("Which one first?"), log=log)
check("learns from Nabin's edit and uses it at once", v["nd_explains"][0]["you"].startswith("Fair enough") and "You: Fair enough, they really are different." in p[0])
s, *_ = run([mine, thread("a", "U1", "@v", "Nolan", 300, [rep("r1", OWN, "@me", "Which one?", 200), rep("r2", "U1", "@v", "Inception", 90)])], say("And why that one?", "Good one, still hurts my head."))
check("no second question in a row", s == [("a", "Good one, still hurts my head.")])
s, *_ = run([thread("a", "U1", "@v", "hi", 1)], lambda p: {"drafts": ["It made $1.8 billion.\nWould you watch it twice?\nMore film stories here if you subscribe."]})
check("first comment works", s and s[0][0] == "first")
check("never tries to change their mind", "argues" in (brain.problems("Our point was he is the first megastar. Does that change your view on the gamble?", known="", comment="I don't buy this at all") or ""))
check("Hinglish does not get Devanagari", brain.problems("हाँ भाई", known="", comment="bhai sach hai kya") is not None and brain.problems("haan bhai sach hai", known="", comment="bhai sach hai kya") is None)
import importlib, io, urllib.error
w = importlib.reload(w); calls, limit = [], ["gemini-3.6-flash"]
def fake(req, timeout=0):
    calls.append(req.full_url.split("models/")[1].split(":")[0])
    if calls[-1] in limit: raise urllib.error.HTTPError(req.full_url, 429, "x", {}, io.BytesIO(b"GenerateRequestsPerDayPerProject"))
    return type("X", (), {"__enter__": lambda s: s, "__exit__": lambda *a: None, "read": lambda s: json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps({"a": 1})}]}}]}).encode()})()
w.urllib.request.urlopen = fake
w.ask("x"); w.ask("x")
check("model without quota is asked once, then left alone", calls.count(w.GEMINI_MODEL) == 1 and len(calls) == 3)
check("the second strong model takes over", calls[1] == calls[2] == "gemini-3.8-flash")
limit.append("gemini-3.8-flash")
try: w.ask("x"); late = False
except w.Later: late = True
check("no requests left: waits, the light model never writes", late and "gemini-3.5-flash-lite" not in calls)
w.GROQ_KEY, groq = "g", []
def both(req, timeout=0):
    if "groq" not in req.full_url: return fake(req, timeout)
    groq.append(json.loads(req.data)["model"])
    return type("X", (), {"__enter__": lambda s: s, "__exit__": lambda *a: None, "read": lambda s: json.dumps({"choices": [{"message": {"content": json.dumps({"a": 1})}}]}).encode()})()
w.urllib.request.urlopen = both
w.ask("x"); check("Groq is the third writer", groq == [w.GROQ_MODEL])
w.ask("x", strict=True); check("the light model only checks", calls[-1] == "gemini-3.5-flash-lite")
s, _, _, _, _, d = run([mine, thread("a", "U1", "@v", "2:13 which actor was she talking about? Nothing to do with the freeze.", 60)], say("We just included it to show something."))
check("a possible mistake goes to Nabin, no excuses", not s and "wrong" in (d / "n.csv").read_text())
print("ALL GOOD" if not ok else f"{ok} FAILED"); sys.exit(bool(ok))
