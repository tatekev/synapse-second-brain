"""Regression tests for the Nov 9 formal-verification findings (F1-F5).

A Telegram retry or edit makes no second note, an error after the save is reported
honestly, the raw note is saved before enrich, a double-tapped share hands out one live
link, and a due reminder or digest goes out once even with two schedulers, and the
scheduler keeps America/Chicago hours.

    python -m tests.test_reliability
"""
import os
import subprocess
import sys
import tempfile
import threading

TMP = tempfile.mkdtemp(prefix="synapse-rel-")
os.environ["SYNAPSE_DATA_DIR"] = TMP
os.environ["SYNAPSE_DB"] = os.path.join(TMP, "t.db")
os.environ["TELEGRAM_BOT_TOKEN"] = "123:FAKE"
os.environ["TELEGRAM_WEBHOOK_SECRET"] = "hooksecret"
os.environ["ALLOWED_TELEGRAM_IDS"] = "777"
os.environ["SYNAPSE_SCHEDULER"] = "0"
os.environ.pop("ANTHROPIC_API_KEY", None)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import config, db, ingest, llm, scheduler, telegram  # noqa: E402
import app.main as M  # noqa: E402

PASS, FAIL = [], []
SENT = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def fake_call(method, **params):
    SENT.append((method, params))
    return {"ok": True, "result": {"message_id": len(SENT)}}


telegram.call = fake_call


def texts():
    return [p.get("text", "") for m, p in SENT if m == "sendMessage"]


def upd(update_id, text, message_id=1, kind="message"):
    return {"update_id": update_id, kind: {"message_id": message_id, "chat": {"id": 777},
            "from": {"id": 777, "first_name": "K"}, "text": text, "date": 0}}


def notes():
    return db.q1("SELECT COUNT(*) c FROM notes")["c"]


def reset():
    SENT.clear()
    for t in ("notes", "reminders", "kv", "revoked_shares"):
        db.ex(f"DELETE FROM {t}")


def telegram_capture():
    print("\n— F1 retries and edits —")
    reset()
    u = upd(1001, "buy oat milk and call the vet")
    telegram.handle_update(u)
    telegram.handle_update(u)
    check("same update_id twice saves one note", notes() == 1, notes())
    check("the retry sends no second reply", len(texts()) == 1, texts())

    reset()
    telegram.handle_update(upd(1002, "meeting notes: draft budget", message_id=7))
    telegram.handle_update(upd(1003, "meeting notes: draft budget v2", message_id=7,
                               kind="edited_message"))
    body = db.q1("SELECT body FROM notes")["body"]
    check("an edit makes no second note", notes() == 1, notes())
    check("the note keeps the first text", body == "meeting notes: draft budget", body)
    check("the edit gets told what happened", "kept the note" in texts()[-1], texts()[-1])

    print("\n— F2 error after the save —")
    reset()
    real = ingest.autolink
    ingest.autolink = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected"))
    telegram.handle_update(upd(1004, "idea: label the garage shelves"))
    ingest.autolink = real
    check("note saved despite the late error", notes() == 1, notes())
    check("no resend request after a save", not any("try sending" in t.lower() for t in texts()), texts())

    reset()
    real_send = telegram.send
    calls = []
    def flaky_send(chat_id, text, **k):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("telegram down (injected)")
        return real_send(chat_id, text, **k)
    telegram.send = flaky_send
    telegram.handle_update(upd(1005, "a thought whose saved card fails to send"))
    telegram.send = real_send
    check("failed saved-card reply still says it saved", "No need to resend" in calls[-1], calls)

    reset()
    real_capture = ingest.capture
    ingest.capture = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db gone (injected)"))
    telegram.handle_update(upd(1006, "never saved"))
    ingest.capture = real_capture
    check("unsaved error asks for a resend", any("nothing was saved" in t for t in texts()), texts())

    print("\n— F3 raw note saved before enrich —")
    reset()
    uid = db.get_or_create_user("777", "K")["id"]
    seen = []
    real_enrich = llm.enrich
    def slow_enrich(*a, **k):
        seen.append(notes())
        raise RuntimeError("LLM timed out (injected)")
    config.ANTHROPIC_API_KEY = "dummy-not-a-key"
    llm.enrich = slow_enrich
    note = ingest.capture(uid, text="remember the pharmacy closes at 6", source="telegram")
    llm.enrich = real_enrich
    config.ANTHROPIC_API_KEY = ""
    row = db.q1("SELECT body FROM notes WHERE id=?", (note["id"],))
    check("note is in the DB while enrich runs", seen == [1], seen)
    check("enrich failure keeps the raw text", row["body"] == "remember the pharmacy closes at 6", row["body"])
    check("enrich failure is flagged", note["_extra"].get("enrich_failed") is True, note["_extra"])
    check("raw note is searchable",
          db.q1("SELECT 1 FROM fts_map WHERE note_id=?", (note["id"],)) is not None)


def share_double_tap():
    print("\n— F4 double-tapped share —")
    reset()
    uid = db.get_or_create_user("777", "K")["id"]
    tok = db.new_id(24)
    db.ex("INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)",
          (tok, uid, db.now(), db.now() + 3600))
    nid = ingest.capture(uid, text="first note", source="web", enrich=False)["id"]
    bar = threading.Barrier(2)
    real_mint = M._mint_share_id
    minted = []
    def mint(table):
        sid = real_mint(table)
        minted.append(sid)
        bar.wait(timeout=5)
        return sid
    M._mint_share_id = mint
    out = []
    def tap():
        c = M.app.test_client(); c.set_cookie("sy", tok)
        out.append(c.post(f"/api/notes/{nid}/share").get_json()["share_id"])
    ts = [threading.Thread(target=tap) for _ in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    M._mint_share_id = real_mint
    stored = db.q1("SELECT share_id FROM notes WHERE id=?", (nid,))["share_id"]
    loser = [s for s in minted if s != stored]
    c = M.app.test_client()
    check("both taps get the stored link", out == [stored, stored], (out, stored))
    check("the stored link opens", c.get(f"/s/{stored}").status_code == 200)
    check("the unused id is retired", len(loser) == 1 and
          db.q1("SELECT 1 FROM revoked_shares WHERE share_id=?", (loser[0],)) is not None, loser)
    c.set_cookie("sy", tok)
    again = c.post(f"/api/notes/{nid}/share").get_json()["share_id"]
    check("a later tap returns the same link", again == stored, again)
    html = open(os.path.join(ROOT, "app/static/index.html"), encoding="utf-8").read()
    check("share button disables while the request runs", "b.disabled=true" in html)


def scheduler_once():
    print("\n— F5 one send per reminder and digest —")
    reset()
    uid = db.get_or_create_user("777", "K")["id"]
    db.ex("INSERT INTO reminders(user_id,text,due_at,created_at) VALUES(?,?,?,?)",
          (uid, "call the vet", db.now() - 60, db.now() - 3600))
    real_send = telegram.send
    def send_with_second_tick(chat_id, text, **k):
        if len(SENT) == 0:
            scheduler.due_reminders()   # another scheduler ticks while this send is in flight
        return real_send(chat_id, text, **k)
    telegram.send = send_with_second_tick
    scheduler.due_reminders()
    telegram.send = real_send
    check("overlapping ticks send a reminder once",
          sum("call the vet" in t for t in texts()) == 1, texts())

    reset()
    db.ex("INSERT INTO reminders(user_id,text,due_at,created_at) VALUES(?,?,?,?)",
          (uid, "water the plants", db.now() - 60, db.now() - 3600))
    telegram.send = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("telegram down (injected)"))
    try:
        scheduler.due_reminders()
    except RuntimeError:
        pass
    telegram.send = real_send
    check("a failed send leaves the reminder due",
          db.q1("SELECT sent_at FROM reminders")["sent_at"] is None)
    scheduler.due_reminders()
    check("it goes out on the next tick", any("water the plants" in t for t in texts()), texts())

    check("a kv key is claimed once", db.kv_claim("last_digest", "2026-W45") and
          not db.kv_claim("last_digest", "2026-W45"))
    check("a new week claims again", db.kv_claim("last_digest", "2026-W46"))

    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl,sys,time;f=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX);"
         "print('held',flush=True);time.sleep(30)", str(config.DATA_DIR / "scheduler.lock")],
        stdout=subprocess.PIPE, text=True)
    holder.stdout.readline()
    check("a second process does not get the scheduler", scheduler._hold_lock() is False)
    holder.kill(); holder.wait()
    check("it takes over once the holder exits", scheduler._hold_lock() is True)


TZ_PROBE = r"""
import datetime as dt, json, sys, time
sys.path.insert(0, sys.argv[1])
from app import config, db, ingest, scheduler
db.init_db()
config.DIGEST_DAY, config.DIGEST_HOUR, config.RESURFACE_HOUR = 6, 9, 8
fired = []
scheduler.db.kv_claim = lambda k, v: fired.append(k) or False

class Frozen(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return dt.datetime.fromtimestamp(NOW, tz)
scheduler.dt = type("M", (), {"datetime": Frozen, "date": type("D", (), {
    "today": staticmethod(lambda: Frozen.now().date())})})
out = {}
for label, NOW in (("15:00Z", 1794754800), ("09:00Z", 1794733200)):
    fired.clear()
    scheduler.weekly_digest(); scheduler.morning_resurface()
    out[label] = sorted(fired)
base = dt.datetime.fromtimestamp(1794754800)
due = ingest.parse_when("tomorrow at 9am", base)
out["reminder_utc_hour"] = dt.datetime.fromtimestamp(due, dt.timezone.utc).hour
print(json.dumps(out))
"""


def scheduler_local_time():
    print("\n— scheduler runs on America/Chicago —")
    fly = open(os.path.join(ROOT, "fly.toml"), encoding="utf-8").read()
    docker = open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8").read()
    check("fly.toml sets TZ=America/Chicago", 'TZ = "America/Chicago"' in fly)
    check("Dockerfile sets TZ=America/Chicago", "ENV TZ=America/Chicago" in docker)

    def probe(tz):
        env = dict(os.environ, TZ=tz, SYNAPSE_DATA_DIR=tempfile.mkdtemp(prefix="synapse-tz-"))
        env["SYNAPSE_DB"] = os.path.join(env["SYNAPSE_DATA_DIR"], "t.db")
        r = subprocess.run([sys.executable, "-c", TZ_PROBE, ROOT], env=env,
                           capture_output=True, text=True, timeout=60)
        import json
        return json.loads(r.stdout.strip().splitlines()[-1]) if r.returncode == 0 else {"err": r.stderr[-300:]}

    chi = probe("America/Chicago")
    # Sun Nov 15 2026: 15:00Z is 9:00 AM CST, 09:00Z is 3:00 AM CST.
    check("digest and resurface fire at 9:00 AM Chicago", chi.get("15:00Z") == ["last_digest", "last_resurface"], chi)
    check("nothing fires at 3:00 AM Chicago", chi.get("09:00Z") == [], chi)
    check("'tomorrow at 9am' is 9 AM Chicago (15:00Z)", chi.get("reminder_utc_hour") == 15, chi)
    utc = probe("UTC")
    check("control: on UTC the digest fires at 3:00 AM Chicago", "last_digest" in utc.get("09:00Z", []), utc)


def main():
    db.init_db()
    telegram_capture()
    share_double_tap()
    scheduler_once()
    scheduler_local_time()
    print(f"\n{'='*54}\n  {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("  failing: " + ", ".join(FAIL))
    print("=" * 54)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
