"""Answers the last real comments again and shows old and new next to each other. Posts nothing, saves nothing.
On GitHub: Actions > YouTube Comment Watcher > Run workflow > preview = 1
preview = groq: only Groq writes, so the free Gemini writing limit is not touched"""
import json, os, sys
import brain, watcher as w

N = int(os.environ.get("PREVIEW_COUNT", "4") or "4")
rows = [json.loads(x) for x in w.ACTIVITY_JSONL.read_text(encoding="utf-8").splitlines() if x.strip()]
rows = [r for r in rows if r["action"] == "reply" and r["turn"] == 1][-N:]
if os.environ.get("PREVIEW", "").lower() == "groq":
    w._RESTING.update({w.GEMINI_MODEL: "off for this test", w.GEMINI_SECOND_MODEL: "off for this test"})
by_name, yts, cache, recent, voice, bad = {c["name"]: c for c in w.CHANNELS}, {}, {}, [], w.load_voice(), 0
for r in rows:
    ch, vid = by_name.get(r["channel"]), r["video_id"]
    if not ch:
        continue
    try:
        yt = yts.get(ch["key"]) or yts.setdefault(ch["key"], w.build("youtube", "v3", credentials=w.load_credentials(ch["env_var"]), cache_discovery=False))
        sn = yt.videos().list(part="snippet", id=vid).execute()["items"][0]["snippet"]
        tr = w.video_transcript(yt, vid, ch["transcript_langs"], cache)
        print(f"\n{'=' * 90}\n{ch['name']} | {sn['title'][:70]} | transcript: {len(tr)} letters\nTHEY : {r['viewer_comment']}\nOLD  : {r['our_reply']}")
        a = brain.reply(w.ask, ch, title=sn["title"], desc=sn.get("description", ""), transcript=tr, who=r["viewer_handle"], comment=r["viewer_comment"],
                        allow_sub=True, recent=recent[-8:], own=voice.get(ch["key"], []))
        recent.append(w._extract_opener(a["text"]))
        print(f"NEW  : {a['text']}\n       ({a['mood']}: {a['means']})")
    except brain.NoReply as e:
        print(f"NEW  : (stays silent, {e})")
    except w.Later as e:
        print(f"NEW  : (waits, {e})")
    except Exception as e:
        bad += 1
        print(f"ERROR: {type(e).__name__}: {e}")
sys.exit(1 if rows and bad == len(rows) else 0)
