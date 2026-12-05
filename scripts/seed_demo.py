"""Seed a realistic demo brain so you can click around before wiring Telegram.

    python -m scripts.seed_demo
"""
import datetime as dt
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, embeddings, ingest, llm, search  # noqa: E402

THOUGHTS = [
    ("The best product ideas come from being annoyed by something twice. Once is noise, "
     "twice is a pattern worth building against.", 220, ["product", "ideas"]),
    ("Pricing thought: nobody buys 'storage'. They buy 'never lose the thing again'. "
     "Price against the fear, not the feature.", 205, ["pricing", "startup"]),
    ("Read a piece today arguing that note-taking apps fail because capture and retrieval "
     "are designed by different people. Capture wants zero friction, retrieval wants "
     "structure. Everything good resolves that tension automatically.", 190, ["pkm", "product"]),
    ("Talked to Marcus about the Northfield project. He thinks we're overbuilding the admin side. "
     "He's probably right — nobody has ever asked for it.", 175, ["northfield", "marcus", "product"]),
    ("Remind me Friday to send the revised budget to the finance office.", 160, ["northfield", "admin"]),
    ("Running thought: the thing I keep avoiding is the thing that would unblock everything "
     "else. Every single time. Why do I keep needing to relearn this.", 150, ["habits", "self"]),
    ("Pricing again — three tiers always beats two because the middle one is a decoy that "
     "makes the top one feel reasonable. But only if the top tier is genuinely better, not "
     "just more of the same.", 140, ["pricing", "startup"]),
    ("Idea: a tool that texts you back your own old thoughts at the exact moment they'd be "
     "useful. Not random resurfacing — contextual. If I'm writing about pricing, show me "
     "everything I've ever thought about pricing.", 128, ["ideas", "pkm", "product"]),
    ("The Northfield thing is going to need a real budget conversation. I keep deferring it "
     "because I don't want to hear no.", 115, ["northfield", "self"]),
    ("Quote from somewhere: 'You don't have a memory problem, you have a retrieval problem.' "
     "That's the whole pitch right there.", 100, ["pkm", "quotes"]),
    ("Marcus sent over the competitor teardown. Their onboarding is four screens before you "
     "can do anything. Ours should be one: type a thought.", 88, ["product", "marcus", "northfield"]),
    ("I write better at 6am than at any other time and I keep scheduling meetings then. "
     "Fix the calendar, not the willpower.", 75, ["habits", "self"]),
    ("Feature idea: weekly letter that tells you what you were actually preoccupied with. "
     "Most people have no idea what they think about most.", 62, ["ideas", "product"]),
    ("Pricing decision: going with $12/mo. Below the thinking threshold, above the "
     "'is this real' threshold.", 48, ["pricing", "decision", "startup"]),
    ("Went back through six months of notes tonight. Half of them I have no memory of "
     "writing. The other half I've had the same idea about four separate times.", 35, ["self", "pkm"]),
    ("Building the thing I wanted to exist is the only reliable motivation I have.", 22, ["self", "product"]),
    ("Question I keep not answering: do I want this to be a business or a tool I use? "
     "Those are different products.", 14, ["startup", "self"]),
    ("The admin panel Marcus warned about is now three weeks of work and still nobody has "
     "asked for it. He was right.", 6, ["northfield", "marcus", "product"]),
    ("Small win: search finally feels instant. Sub-100ms on 2000 notes. That changes how "
     "often I actually use it.", 2, ["product", "wins"]),
    ("Thinking about how much of what I 'know' is just stuff I read once and never revisited. "
     "Retrieval is the whole game.", 1, ["pkm", "self"]),
]


def main():
    db.init_db()
    user = db.q1("SELECT * FROM users ORDER BY id LIMIT 1") or db.get_or_create_user(None, "demo")
    uid = user["id"]
    print(f"seeding into user {uid} (llm={'on' if llm.available() else 'off — using heuristics'})")

    now = db.now()
    for text, days_ago, tags in THOUGHTS:
        info = llm.enrich(text) if llm.available() else llm._enrich_fallback(text, "note")
        title = info.get("title") or llm._fallback_title(text)
        ts = now - days_ago * 86400 + random.randint(0, 40000)
        cur = db.ex(
            "INSERT INTO notes(user_id,kind,title,body,summary,source,meta,created_at,updated_at,share_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (uid, info.get("kind", "note"), title, text, info.get("summary"), "seed", "{}",
             ts, ts, None))  # private by default, like real captures
        nid = cur.lastrowid
        names = db.set_note_tags(nid, uid, tags)
        db.fts_index(nid, title, text, " ".join(names))
        v = embeddings.embed_one(f"{title}\n{text}")
        db.ex("UPDATE notes SET embedding=?, embed_model=? WHERE id=?",
              (db.vec_to_blob(v), embeddings.model_name(), nid))
        print(f"  · {title[:64]}")

    for r in db.q("SELECT id FROM notes WHERE user_id=?", (uid,)):
        ingest.autolink(r["id"], uid)

    n = db.q1("SELECT COUNT(*) c FROM notes WHERE user_id=?", (uid,))["c"]
    c = db.q1("SELECT COUNT(*) c FROM connections", ())["c"]
    print(f"\ndone: {n} notes, {c} connections, index={embeddings.model_name()}")

    token = db.new_id(24)
    db.ex("INSERT INTO sessions(token,user_id,created_at,expires_at,label) VALUES(?,?,?,?,?)",
          (token, uid, db.now(), db.now() + 90 * 86400, "seed"))
    print(f"login: http://localhost:{os.environ.get('PORT','8080')}/auth/{token}")


if __name__ == "__main__":
    main()
