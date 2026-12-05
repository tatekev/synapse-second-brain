"""Flask app: Telegram webhook + JSON API + the web/PWA front end."""
from __future__ import annotations

import functools
import html
import io
import json
import mimetypes
import os
import re
import secrets
from pathlib import Path

from flask import (Flask, Response, abort, g, jsonify, redirect, request,
                   send_file, send_from_directory)

from . import brain, config, db, ingest, llm, sanitize, scheduler, search, telegram

STATIC = Path(__file__).parent / "static"
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_MB * 1024 * 1024

db.init_db()


# ------------------------------------------------------------------ auth


def current_user():
    token = request.cookies.get("sy") or request.headers.get("X-Synapse-Token", "")
    if not token:
        return None
    row = db.q1("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.token=? AND s.expires_at>?", (token, db.now()))
    return row


def require_user(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        u = current_user()
        if not u:
            return jsonify({"error": "unauthorized",
                            "hint": "Send /app to your Telegram bot for a login link."}), 401
        g.user = u
        return fn(*a, **kw)
    return wrapper


@app.get("/auth/<token>")
def auth(token):
    """Safari-friendly login: set cookie on a 200 page, then Continue.

    Setting the session cookie only on a 302 redirect is flaky in Safari /
    when Telegram's in-app browser hands off to Safari (separate cookie jar).
    """
    row = db.q1("SELECT * FROM sessions WHERE token=? AND expires_at>?", (token, db.now()))
    if not row:
        return _page("<h1>Link expired</h1><p>Send <code>/app</code> to your bot "
                     "for a fresh one.</p>"), 401
    doc = _page(
        f"<h1>You're in</h1>"
        f"<p class='meta'>Session saved for this browser.</p>"
        f"<p><a href='/' style='display:inline-block;padding:.7rem 1.1rem;"
        f"background:#7dd3c0;color:#0b0d10;border-radius:10px;font-weight:600;"
        f"text-decoration:none'>Continue to {html.escape(config.APP_NAME)}</a></p>"
        f"<p class='meta'>If you opened this inside Telegram, tap ··· → "
        f"<b>Open in Safari</b>, then send <code>/app</code> again and use that link.</p>"
        f"<script>setTimeout(function(){{location.replace('/')}},400)</script>"
    )
    resp = app.make_response(doc)
    resp.headers["Cache-Control"] = "no-store"
    resp.set_cookie(
        "sy", token,
        max_age=90 * 86400,
        httponly=True,
        samesite="Lax",
        secure=config.BASE_URL.startswith("https"),
        path="/",
    )
    return resp


@app.post("/api/logout")
def logout():
    token = request.cookies.get("sy")
    if token:
        db.ex("DELETE FROM sessions WHERE token=?", (token,))
    r = jsonify({"ok": True})
    r.delete_cookie("sy")
    return r


# ------------------------------------------------------------------ telegram


@app.post("/tg/<secret>")
def tg_webhook(secret):
    if secret != config.TELEGRAM_SECRET:
        abort(404)
    hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    expected = re.sub(r"[^A-Za-z0-9_-]", "", config.TELEGRAM_SECRET)[:256]
    if hdr and hdr != expected:
        abort(403)
    telegram.handle_update(request.get_json(force=True, silent=True) or {})
    return "", 200


def _secret_matches(got: str) -> bool:
    expected = config.SECRET_KEY or ""
    if not expected or len(got) != len(expected):
        return False
    return secrets.compare_digest(got, expected)


@app.get("/setup")
def setup():
    """Visit once after deploy to register the webhook.

    The link includes the server secret so a stranger cannot point the bot
    at another host. `/setup?key=<SYNAPSE_SECRET>`.
    """
    if not _secret_matches(request.args.get("key", "")):
        abort(404)
    if not config.TELEGRAM_TOKEN:
        return jsonify({"error": "TELEGRAM_BOT_TOKEN not set"}), 400
    base = request.args.get("base") or config.BASE_URL
    hook = telegram.set_webhook(base)
    cmds = telegram.set_commands()
    me = telegram.call("getMe")
    return jsonify({"webhook": hook, "commands": cmds, "bot": me.get("result", {}),
                    "base_url": base, "config": config.summary()})


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, **config.summary()})


# ------------------------------------------------------------------ notes API


@app.get("/api/me")
@require_user
def api_me():
    return jsonify({"user": {"id": g.user["id"], "name": g.user["name"]},
                    "app": config.APP_NAME, "tagline": config.TAGLINE,
                    "llm": llm.available(), "guilt_mechanics": config.GUILT_MECHANICS,
                    "stats": brain.stats(g.user["id"])})


@app.get("/api/notes")
@require_user
def api_notes():
    uid = g.user["id"]
    qtext = request.args.get("q", "").strip()
    tag = request.args.get("tag", "").strip()
    kind = request.args.get("kind", "").strip()
    limit = min(int(request.args.get("limit", 40)), 200)
    offset = int(request.args.get("offset", 0))
    starred = request.args.get("starred") == "1"

    if qtext:
        return jsonify({"notes": search.attach_connection_counts(
            search.hybrid(uid, qtext, limit=limit, tag=tag, kind=kind,
                          include_archived=True))})
    sql = "SELECT n.* FROM notes n"
    args: list = []
    where = ["n.user_id=?", "n.archived=0"]
    args.append(uid)
    if tag:
        sql += " JOIN note_tags nt ON nt.note_id=n.id JOIN tags t ON t.id=nt.tag_id"
        where.append("t.name=?")
        args.append(tag.lower().lstrip("#"))
    if kind:
        where.append("n.kind=?")
        args.append(kind)
    if starred:
        where.append("n.starred=1")
    sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY n.pinned DESC, n.created_at DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    rows = db.q(sql, args)
    return jsonify({"notes": search.attach_connection_counts(
        [search._pack(r, 0.0) for r in rows])})


@app.post("/api/notes")
@require_user
def api_create_note():
    uid = g.user["id"]
    if request.files:
        f = list(request.files.values())[0]
        data = f.read()
        note = ingest.capture(uid, source="web", file_bytes=data,
                              file_name=f.filename or "upload",
                              mime=f.mimetype or "",
                              caption=request.form.get("text", ""))
        return jsonify(note)
    payload = request.get_json(force=True, silent=True) or {}
    text = (payload.get("text") or "").strip()
    if not text:
        return jsonify({"error": "empty"}), 400
    note = ingest.capture(uid, text=text, source="web",
                          enrich=payload.get("enrich", True))
    return jsonify(note)


@app.get("/api/notes/<int:nid>")
@require_user
def api_note(nid):
    row = db.q1("SELECT * FROM notes WHERE id=? AND user_id=?", (nid, g.user["id"]))
    if not row:
        abort(404)
    d = search._pack(row, 1.0)
    # Only surface links that clear the same bar autolink uses, so the panel shows
    # real connections rather than a padded list of near-misses.
    d["related"] = search.similar_to(nid, g.user["id"], limit=6,
                                     min_score=config.AUTOLINK_THRESHOLD * 0.8)
    d["files"] = [dict(r) for r in db.q("SELECT id,orig_name,mime,bytes FROM files WHERE note_id=?",
                                        (nid,))]
    return jsonify(d)


@app.patch("/api/notes/<int:nid>")
@require_user
def api_patch_note(nid):
    row = db.q1("SELECT * FROM notes WHERE id=? AND user_id=?", (nid, g.user["id"]))
    if not row:
        abort(404)
    p = request.get_json(force=True, silent=True) or {}
    sets, args = [], []
    for f in ("title", "body", "summary", "kind", "starred", "archived", "pinned"):
        if f in p:
            sets.append(f"{f}=?")
            args.append(p[f])
    if sets:
        sets.append("updated_at=?")
        args += [db.now(), nid]
        db.ex(f"UPDATE notes SET {','.join(sets)} WHERE id=?", args)
    if "tags" in p:
        db.set_note_tags(nid, g.user["id"], p["tags"])
    row = db.q1("SELECT * FROM notes WHERE id=?", (nid,))
    db.fts_index(nid, row["title"], row["body"], " ".join(db.note_tags(nid)))
    return jsonify(search._pack(row, 1.0))


@app.delete("/api/notes/<int:nid>")
@require_user
def api_delete_note(nid):
    if not db.delete_note(g.user["id"], nid):
        abort(404)
    return jsonify({"ok": True})


@app.get("/api/notes/<int:nid>/file/<int:fid>")
@require_user
def api_note_file(nid, fid):
    row = db.q1("SELECT f.* FROM files f JOIN notes n ON n.id=f.note_id "
                "WHERE f.id=? AND f.note_id=? AND n.user_id=?", (fid, nid, g.user["id"]))
    if not row or not Path(row["path"]).exists():
        abort(404)
    return send_file(row["path"], mimetype=row["mime"] or "application/octet-stream",
                     download_name=row["orig_name"] or "file")


# ------------------------------------------------------------------ brain API


@app.post("/api/ask")
@require_user
def api_ask():
    p = request.get_json(force=True, silent=True) or {}
    question = (p.get("q") or "").strip()
    if not question:
        return jsonify({"error": "empty"}), 400
    return jsonify(brain.ask(g.user["id"], question, thread=p.get("thread", "default")))


@app.get("/api/chat")
@require_user
def api_chat_history():
    rows = db.q("SELECT role,content,citations,created_at FROM chats "
                "WHERE user_id=? AND thread=? ORDER BY id DESC LIMIT 40",
                (g.user["id"], request.args.get("thread", "default")))
    out = []
    for r in reversed(rows):
        out.append({"role": r["role"], "content": r["content"],
                    "citations": json.loads(r["citations"] or "[]"),
                    "at": r["created_at"]})
    return jsonify({"messages": out})


@app.delete("/api/chat")
@require_user
def api_chat_clear():
    db.ex("DELETE FROM chats WHERE user_id=? AND thread=?",
          (g.user["id"], request.args.get("thread", "default")))
    return jsonify({"ok": True})


@app.post("/api/write")
@require_user
def api_write():
    p = request.get_json(force=True, silent=True) or {}
    res = brain.write(g.user["id"], p.get("kind", "summary"),
                      p.get("selector", "last 15"), p.get("instruction", ""))
    return jsonify(res), (400 if res.get("error") else 200)


@app.get("/api/outputs")
@require_user
def api_outputs():
    rows = db.q("SELECT id,kind,title,share_id,created_at FROM outputs WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT 60", (g.user["id"],))
    return jsonify({"outputs": [dict(r) for r in rows]})


@app.get("/api/outputs/<int:oid>")
@require_user
def api_output(oid):
    row = db.q1("SELECT * FROM outputs WHERE id=? AND user_id=?", (oid, g.user["id"]))
    if not row:
        abort(404)
    return jsonify(dict(row))


@app.get("/api/themes")
@require_user
def api_themes():
    return jsonify({"themes": brain.themes(g.user["id"], top=int(request.args.get("n", 14)))})


@app.get("/api/constellation")
@require_user
def api_constellation():
    return jsonify(brain.constellation(g.user["id"]))


@app.get("/api/resurface")
@require_user
def api_resurface():
    picks = brain.on_this_day(g.user["id"]) or brain.resurface(g.user["id"], 3)
    return jsonify({"notes": picks})


@app.get("/api/reminders")
@require_user
def api_reminders():
    rows = db.q("SELECT * FROM reminders WHERE user_id=? AND done=0 ORDER BY due_at",
                (g.user["id"],))
    return jsonify({"reminders": [dict(r) for r in rows]})


@app.post("/api/reminders/<int:rid>/done")
@require_user
def api_reminder_done(rid):
    db.ex("UPDATE reminders SET done=1 WHERE id=? AND user_id=?", (rid, g.user["id"]))
    return jsonify({"ok": True})


@app.get("/api/tags")
@require_user
def api_tags():
    rows = db.q("SELECT t.name, t.kind, COUNT(*) n FROM tags t "
                "JOIN note_tags nt ON nt.tag_id=t.id JOIN notes o ON o.id=nt.note_id "
                "WHERE t.user_id=? AND o.archived=0 GROUP BY t.id ORDER BY n DESC LIMIT 200",
                (g.user["id"],))
    return jsonify({"tags": [dict(r) for r in rows]})


@app.get("/api/export")
@require_user
def api_export():
    data = brain.export_markdown(g.user["id"])
    return send_file(io.BytesIO(data), mimetype="application/zip",
                     as_attachment=True, download_name="synapse-export.zip")


# ------------------------------------------------------------------ sharing
# Private by default: nothing gets a share_id at capture. A public link exists only
# after the owner asks for one (POST .../share) and disappears when revoked (DELETE).

_SHARE_TABLES = {"notes": "notes", "outputs": "outputs"}


def _share_url(share_id: str) -> str:
    base = config.BASE_URL if config.BASE_URL and "localhost" not in config.BASE_URL \
        else request.host_url.rstrip("/")
    return f"{base}/s/{share_id}"


_SHARE_PREFIX = {"notes": "n", "outputs": "o"}


def _mint_share_id(table: str) -> str:
    """A fresh id from this table's prefix. Never one that was used or revoked."""
    prefix = _SHARE_PREFIX[table]
    for _ in range(8):
        sid = prefix + db.new_id(9)
        if not db.share_id_taken(sid):
            return sid
    abort(503)


def _share_state(table: str, item_id: int, uid: int, create: bool | None):
    """create=True mints (idempotent), False revokes, None just reads."""
    t = _SHARE_TABLES[table]
    row = db.q1(f"SELECT id, share_id FROM {t} WHERE id=? AND user_id=?", (item_id, uid))
    if not row:
        abort(404)
    sid = row["share_id"]
    if create is True and not sid:
        fresh = _mint_share_id(table)
        cur = db.ex(f"UPDATE {t} SET share_id=? WHERE id=? AND user_id=? AND share_id IS NULL",
                    (fresh, item_id, uid))
        if cur.rowcount == 1:
            sid = fresh
        else:
            # A second tap won the race. Retire this id unused and hand back the stored one.
            db.release_share(fresh)
            sid = db.q1(f"SELECT share_id FROM {t} WHERE id=? AND user_id=?",
                        (item_id, uid))["share_id"]
    elif create is False and sid:
        db.release_share(sid)
        sid = None
    return jsonify({"id": item_id, "shared": bool(sid), "share_id": sid,
                    "url": _share_url(sid) if sid else None})


@app.get("/api/notes/<int:nid>/share")
@require_user
def api_note_share_get(nid):
    return _share_state("notes", nid, g.user["id"], None)


@app.post("/api/notes/<int:nid>/share")
@require_user
def api_note_share(nid):
    return _share_state("notes", nid, g.user["id"], True)


@app.delete("/api/notes/<int:nid>/share")
@require_user
def api_note_unshare(nid):
    return _share_state("notes", nid, g.user["id"], False)


@app.get("/api/outputs/<int:oid>/share")
@require_user
def api_output_share_get(oid):
    return _share_state("outputs", oid, g.user["id"], None)


@app.post("/api/outputs/<int:oid>/share")
@require_user
def api_output_share(oid):
    return _share_state("outputs", oid, g.user["id"], True)


@app.delete("/api/outputs/<int:oid>/share")
@require_user
def api_output_unshare(oid):
    return _share_state("outputs", oid, g.user["id"], False)


# No script may run on a public page, whatever the note says (defense in depth on top
# of escaping + sanitizing).
SHARE_CSP = ("default-src 'none'; img-src https: http:; style-src 'unsafe-inline'; "
             "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def _public(html_doc: str) -> Response:
    r = Response(html_doc, mimetype="text/html")
    r.headers["Content-Security-Policy"] = SHARE_CSP
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    r.headers["X-Robots-Tag"] = "noindex, nofollow"
    r.headers["Cache-Control"] = "no-store"  # a revoked link must not live on in any cache
    return r


def _shared_item(share_id: str):
    """The one public document for this id, or None.

    A revoked id stays dead even if a row is later given that string again.
    If a note and a draft somehow carry the same id, neither is served.
    """
    if not share_id:
        return None
    if db.q1("SELECT 1 FROM revoked_shares WHERE share_id=?", (share_id,)):
        return None
    note = db.q1("SELECT * FROM notes WHERE share_id=?", (share_id,))
    out = db.q1("SELECT * FROM outputs WHERE share_id=?", (share_id,))
    if note and out:
        return None
    if note:
        return ("note", note)
    if out:
        return ("output", out)
    return None


@app.get("/s/<share_id>")
def share(share_id):
    found = _shared_item(share_id)
    if not found:
        abort(404)
    kind, row = found
    if kind == "note":
        body = sanitize.markdown_to_safe_html(row["body"] or "")
        return _public(_page(
            f"<article><p class='meta'>{html.escape(search.human_ago(row['created_at']))}</p>"
            f"<h1>{html.escape(row['title'] or '')}</h1>{body}</article>",
            title=row["title"] or config.APP_NAME))
    return _public(_page(
        f"<article>{sanitize.markdown_to_safe_html(row['content'] or '')}</article>",
        title=row["title"] or config.APP_NAME))


# ------------------------------------------------------------------ static / PWA


@app.get("/")
def index():
    if not current_user():
        return _page(
            f"<h1>{html.escape(config.APP_NAME)}</h1><p class='meta'>{html.escape(config.TAGLINE)}</p>"
            "<p>This brain is private. Message your Telegram bot and send "
            "<code>/app</code> to get a login link.</p>", title=config.APP_NAME)
    return send_from_directory(STATIC, "index.html")


@app.get("/manifest.webmanifest")
def manifest():
    return jsonify({
        "name": config.APP_NAME, "short_name": config.APP_NAME,
        "description": config.TAGLINE,
        "start_url": "/", "display": "standalone",
        "background_color": "#0b0d10", "theme_color": "#0b0d10",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml",
                   "purpose": "any maskable"}],
    })


@app.get("/icon.svg")
def icon():
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 512 512'>"
           "<rect width='512' height='512' rx='112' fill='#0b0d10'/>"
           "<g fill='none' stroke='#7dd3c0' stroke-width='14' stroke-linecap='round'>"
           "<path d='M256 128v96M256 288v96M128 256h96M288 256h96'/>"
           "<path d='M168 168l52 52M344 168l-52 52M168 344l52-52M344 344l-52-52'/></g>"
           "<circle cx='256' cy='256' r='42' fill='#7dd3c0'/>"
           "<g fill='#e8b4a0'><circle cx='256' cy='118' r='20'/><circle cx='256' cy='394' r='20'/>"
           "<circle cx='118' cy='256' r='20'/><circle cx='394' cy='256' r='20'/>"
           "<circle cx='158' cy='158' r='15'/><circle cx='354' cy='158' r='15'/>"
           "<circle cx='158' cy='354' r='15'/><circle cx='354' cy='354' r='15'/></g></svg>")
    return Response(svg, mimetype="image/svg+xml")


@app.get("/sw.js")
def sw():
    r = send_from_directory(STATIC, "sw.js", mimetype="application/javascript", max_age=0)
    r.headers["Cache-Control"] = "no-cache"  # browsers pick up a new service worker right away
    return r


@app.get("/static/<path:p>")
def static_files(p):
    return send_from_directory(STATIC, p)


def _page(body_html: str, title: str = "Synapse") -> str:
    """body_html must already be safe HTML; title is plain text and is escaped here."""
    title = html.escape(str(title or ""), quote=True)
    return f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{title}</title><style>
:root{{color-scheme:dark}}
body{{background:#0b0d10;color:#e6e8ea;font:16px/1.65 -apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;
max-width:44rem;margin:0 auto;padding:3rem 1.5rem}}
h1{{font-size:1.9rem;letter-spacing:-.02em;margin:0 0 .4rem}}
a{{color:#7dd3c0}} code{{background:#1a1e24;padding:.15em .4em;border-radius:5px;font-size:.9em}}
.meta{{color:#8b949e;font-size:.9rem;margin-top:0}}
article img{{max-width:100%;border-radius:10px}}
blockquote{{border-left:3px solid #2d333b;margin:1.2em 0;padding-left:1em;color:#adb5bd}}
pre{{background:#14181d;padding:1rem;border-radius:10px;overflow:auto}}
</style></head><body>{body_html}</body></html>"""


scheduler.start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=config.PORT, debug=bool(os.environ.get("SYNAPSE_DEBUG")))
