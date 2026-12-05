"""Drive the bot with realistic Telegram update payloads, API calls mocked.

Proves the whole message loop works: auth gating, capture of every media type,
every slash command, inline-button callbacks, and the webhook route itself.

    python -m tests.test_telegram
"""
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="synapse-tg-")
os.environ["SYNAPSE_DATA_DIR"] = TMP
os.environ["SYNAPSE_DB"] = os.path.join(TMP, "t.db")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:FAKE"
os.environ["TELEGRAM_WEBHOOK_SECRET"] = "hooksecret"
os.environ["ALLOWED_TELEGRAM_IDS"] = "777"
os.environ["SYNAPSE_SCHEDULER"] = "0"
os.environ.pop("ANTHROPIC_API_KEY", None)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, ingest, scheduler, telegram  # noqa: E402
from app.main import app  # noqa: E402

PASS, FAIL = [], []
SENT = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def fake_call(method, **params):
    SENT.append((method, params))
    return {"ok": True, "result": {"message_id": len(SENT), "file_path": "voice/f.ogg"}}


telegram.call = fake_call
telegram.download_file = lambda fid: (FILES[fid], NAMES[fid])
FILES, NAMES = {}, {}


def last_text():
    for m, p in reversed(SENT):
        if m == "sendMessage":
            return p["text"]
    return ""


def all_text():
    return "\n".join(p.get("text", "") for m, p in SENT if m == "sendMessage")


def msg(text="", uid="777", **extra):
    SENT.clear()
    u = {"message": {"message_id": 1, "chat": {"id": int(uid)},
                     "from": {"id": int(uid), "first_name": "Alex"}, "text": text, **extra}}
    telegram.handle_update(u)
    return last_text()


def cb(data, uid="777"):
    SENT.clear()
    telegram.handle_update({"callback_query": {
        "id": "cb1", "data": data, "from": {"id": int(uid)},
        "message": {"message_id": 9, "chat": {"id": int(uid)}}}})
    return SENT


def main():
    db.init_db()

    print("\n— auth —")
    out = msg("hello", uid="555")
    check("stranger rejected", "private" in out.lower(), out)
    check("no user row for stranger",
          db.q1("SELECT COUNT(*) c FROM users WHERE telegram_id='555'", ())["c"] == 0)

    print("\n— onboarding —")
    out = msg("/start")
    check("/start sends help", "brain" in out.lower())
    check("/start includes magic link", "/auth/" in out)
    check("commands registered", any(m == "setMyCommands" for m, _ in SENT))
    uid = db.q1("SELECT id FROM users WHERE telegram_id='777'", ())["id"]

    print("\n— capture —")
    out = msg("Pricing thought: three tiers beats two, the middle one is a decoy.")
    check("text captured", db.q1("SELECT COUNT(*) c FROM notes", ())["c"] == 1)
    check("confirmation names the note", "tiers" in out.lower() or "pricing" in out.lower(), out)
    check("buttons attached", any(p.get("reply_markup") for m, p in SENT if m == "sendMessage"))

    msg("Another pricing note about tiering and decoys and startup revenue.")
    check("second note captured", db.q1("SELECT COUNT(*) c FROM notes", ())["c"] == 2)

    print("\n— media —")
    FILES["ph1"], NAMES["ph1"] = b"\x89PNG\r\n\x1a\n" + b"0" * 40, "photo.jpg"
    out = msg("", photo=[{"file_id": "ph1", "file_size": 900}], caption="whiteboard from standup")
    check("photo captured", db.q1("SELECT COUNT(*) c FROM notes WHERE kind='image'", ())["c"] == 1)
    check("caption kept", "whiteboard" in db.q1(
        "SELECT body FROM notes WHERE kind='image'", ())["body"])

    FILES["v1"], NAMES["v1"] = b"OggS" + b"0" * 60, "voice.ogg"
    out = msg("", voice={"file_id": "v1", "mime_type": "audio/ogg"})
    check("voice captured", db.q1("SELECT COUNT(*) c FROM notes WHERE kind='voice'", ())["c"] == 1)
    check("voice explains missing transcription", "transcri" in out.lower(), out)

    FILES["d1"], NAMES["d1"] = b"budget notes for the dean office", "memo.txt"
    msg("", document={"file_id": "d1", "file_name": "memo.txt", "mime_type": "text/plain"})
    check("document captured", db.q1("SELECT COUNT(*) c FROM notes WHERE kind='doc'", ())["c"] == 1)

    print("\n— commands —")
    check("/find returns matches", "pricing" in msg("/find pricing").lower())
    check("/find with no args explains", "/find" in msg("/find"))
    check("/today lists notes", "notes" in msg("/today").lower())
    check("/themes lists tags", "#" in msg("/themes") or "pricing" in msg("/themes").lower())
    check("/stats renders", "notes" in msg("/stats").lower())
    check("/app returns link", "/auth/" in msg("/app"))
    check("/help renders", "brain" in msg("/help").lower())
    check("/star stars last note", "Starred" in msg("/star"))
    check("star persisted", db.q1("SELECT COUNT(*) c FROM notes WHERE starred=1", ())["c"] == 1)
    check("/todo with none", "reminder" in msg("/todo").lower())
    check("/related responds", bool(msg("/related")))
    check("/write needs llm", "ANTHROPIC" in msg("/write post #pricing"))
    check("unknown command handled", "Unknown" in msg("/bogus"))

    SENT.clear()
    telegram.handle_update({"message": {"message_id": 2, "chat": {"id": 777},
                                        "from": {"id": 777}, "text": "/export"}})
    check("/export sends a document", any(m == "sendDocument" for m, _ in SENT))

    print("\n— ask routing —")
    before = db.q1("SELECT COUNT(*) c FROM notes", ())["c"]
    out = msg("What have I said about pricing?")
    check("bare question still captured when llm is off",
          db.q1("SELECT COUNT(*) c FROM notes", ())["c"] == before + 1)
    out = msg("/ask what about pricing")
    check("/ask answers", bool(out) and len(out) > 10)

    print("\n— callbacks —")
    nid = db.q1("SELECT id FROM notes ORDER BY id DESC LIMIT 1", ())["id"]
    sent = cb(f"star:{nid}")
    check("star callback acked", any(m == "answerCallbackQuery" for m, _ in sent))
    check("star callback toggled",
          db.q1("SELECT starred FROM notes WHERE id=?", (nid,))["starred"] == 1)
    cb(f"star:{nid}")
    check("star callback untoggles",
          db.q1("SELECT starred FROM notes WHERE id=?", (nid,))["starred"] == 0)
    sent = cb(f"rel:{nid}")
    check("related callback responds", any(m == "sendMessage" for m, _ in sent))
    sent = cb(f"del:{nid}")
    check("delete callback removes note",
          db.q1("SELECT COUNT(*) c FROM notes WHERE id=?", (nid,))["c"] == 0)
    check("delete edits the message", any(m == "editMessageText" for m, _ in sent))
    sent = cb("star:99999")
    check("callback on missing note doesn't crash", True)
    sent = cb("star:1", uid="555")
    check("stranger callback rejected",
          any(p.get("text") == "Private." for m, p in sent if m == "answerCallbackQuery"))

    print("\n— reminders + scheduler —")
    db.ex("INSERT INTO reminders(user_id,note_id,text,due_at,created_at) VALUES(?,?,?,?,?)",
          (uid, None, "call the dean", db.now() - 10, db.now()))
    SENT.clear()
    scheduler.due_reminders()
    check("due reminder delivered", any("call the dean" in p.get("text", "")
                                        for m, p in SENT if m == "sendMessage"))
    check("reminder marked sent",
          db.q1("SELECT sent_at FROM reminders WHERE text='call the dean'", ())["sent_at"] is not None)
    SENT.clear()
    scheduler.due_reminders()
    check("reminder not re-sent", not SENT)
    rid = db.q1("SELECT id FROM reminders WHERE text='call the dean'", ())["id"]
    cb(f"done:{rid}")
    check("done callback completes reminder",
          db.q1("SELECT done FROM reminders WHERE id=?", (rid,))["done"] == 1)
    check("/todo shows open reminders", "reminder" in msg("/todo").lower())

    print("\n— webhook route —")
    c = app.test_client()
    r = c.post("/tg/hooksecret", json={"message": {"message_id": 3, "chat": {"id": 777},
                                                   "from": {"id": 777}, "text": "via webhook"}})
    check("webhook accepts valid secret", r.status_code == 200)
    check("webhook actually captured",
          db.q1("SELECT COUNT(*) c FROM notes WHERE body LIKE '%via webhook%'", ())["c"] == 1)
    r = c.post("/tg/nope", json={})
    check("webhook rejects bad path secret", r.status_code == 404)
    r = c.post("/tg/hooksecret", json={}, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"})
    check("webhook rejects bad header token", r.status_code == 403)
    r = c.post("/tg/hooksecret", data="not json", content_type="text/plain")
    check("webhook survives garbage body", r.status_code == 200)

    print("\n— resilience —")
    SENT.clear()
    telegram.handle_update({"message": {"message_id": 4, "chat": {"id": 777},
                                        "from": {"id": 777}}})
    check("empty message handled", "didn't catch" in last_text().lower(), last_text())
    telegram.handle_update({})
    check("empty update handled", True)
    long_note = msg("x " * 3000)
    check("very long capture handled", bool(long_note))

    print(f"\n{'='*54}\n  {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("  failing: " + ", ".join(FAIL))
    print("=" * 54)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
