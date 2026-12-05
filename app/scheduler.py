"""Background loop: due reminders, morning resurfacing, weekly digest.

A plain daemon thread with a 60s tick. No celery, no redis, no cron container.
gunicorn imports the app once per worker, so every worker starts this thread, but only
the one holding an flock on DATA_DIR/scheduler.lock runs jobs. If that worker dies, the
lock frees and another worker takes over on its next tick. Each send also claims its row
or kv key in one SQL statement first, so even two ticks at once can't send twice.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import threading
import time
import traceback

from . import brain, config, db, telegram


def _chat_for(user_row) -> str | None:
    return user_row["telegram_id"]


def due_reminders() -> None:
    now = db.now()
    rows = db.q("SELECT r.*, u.telegram_id FROM reminders r JOIN users u ON u.id=r.user_id "
                "WHERE r.sent_at IS NULL AND r.done=0 AND r.due_at<=?", (now,))
    for r in rows:
        if not r["telegram_id"]:
            continue
        note = db.q1("SELECT title, body FROM notes WHERE id=?", (r["note_id"],))
        extra = f"\n\n_from your note:_ **{note['title']}**" if note else ""
        claimed = db.ex("UPDATE reminders SET sent_at=? WHERE id=? AND sent_at IS NULL",
                        (now, r["id"])).rowcount == 1
        if not claimed:
            continue
        try:
            telegram.send(r["telegram_id"], f"⏰ **{r['text']}**{extra}",
                          buttons=[[{"text": "✅ Done", "callback_data": f"done:{r['id']}"}]])
        except Exception:
            db.ex("UPDATE reminders SET sent_at=NULL WHERE id=?", (r["id"],))
            raise


def morning_resurface() -> None:
    """Once a day: an old thought, back in front of you."""
    today = dt.date.today().isoformat()
    if dt.datetime.now().hour < config.RESURFACE_HOUR:
        return
    if not db.kv_claim("last_resurface", today):
        return
    for u in db.q("SELECT * FROM users WHERE telegram_id IS NOT NULL", ()):
        picks = brain.on_this_day(u["id"])
        label = "📅 **On this day**"
        if not picks:
            picks = brain.resurface(u["id"], 1)
            label = "🕰 **Worth another look**"
        for p in picks[:2]:
            body = (p.get("body") or "")[:500]
            telegram.send(u["telegram_id"],
                          f"{label} · _{p['ago']}_\n\n**{p['title']}**\n{body}",
                          buttons=telegram._note_buttons(p["id"]))


def weekly_digest() -> None:
    now = dt.datetime.now()
    if now.weekday() != config.DIGEST_DAY or now.hour < config.DIGEST_HOUR:
        return
    week = now.strftime("%Y-W%W")
    if not db.kv_claim("last_digest", week):
        return
    for u in db.q("SELECT * FROM users WHERE telegram_id IS NOT NULL", ()):
        d = brain.weekly_digest(u["id"])
        if d:
            telegram.send(u["telegram_id"],
                          f"🧠 **Your week in thought** · {d['count']} notes\n\n{d['content']}")


def tick() -> None:
    for job in (due_reminders, morning_resurface, weekly_digest):
        try:
            job()
        except Exception:
            traceback.print_exc()


_lock_file = None


def _hold_lock() -> bool:
    """True while this process owns the scheduler. Tries again on every call until it does."""
    global _lock_file
    if _lock_file is not None:
        return True
    f = open(config.DATA_DIR / "scheduler.lock", "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _lock_file = f
    return True


def run_forever(interval: int = 60) -> None:
    while True:
        if _hold_lock():
            tick()
        time.sleep(interval)


def start() -> None:
    if not config.ENABLE_SCHEDULER:
        return
    t = threading.Thread(target=run_forever, daemon=True, name="synapse-scheduler")
    t.start()
