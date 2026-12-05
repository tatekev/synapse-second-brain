"""Telegram bot: the front door to your brain.

Send it anything. Text, voice notes, photos, screenshots, PDFs, links, forwards.
Ask it anything. It answers from what you've saved.
"""
from __future__ import annotations

import html
import json
import re
import threading
import traceback
from typing import Any, Optional

import httpx

from . import brain, config, db, ingest, llm, search

API = "https://api.telegram.org"
MAX_LEN = 3900


# ------------------------------------------------------------------ transport


def _url(method: str) -> str:
    return f"{API}/bot{config.TELEGRAM_TOKEN}/{method}"


def call(method: str, **params) -> dict:
    if not config.TELEGRAM_TOKEN:
        return {"ok": False, "error": "no token"}
    files = params.pop("_files", None)
    try:
        with httpx.Client(timeout=60) as c:
            if files:
                data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                        for k, v in params.items()}
                r = c.post(_url(method), data=data, files=files)
            else:
                r = c.post(_url(method), json=params)
            return r.json()
    except Exception as e:
        return {"ok": False, "error": str(e)}


def send(chat_id: int | str, text: str, buttons: Optional[list] = None,
         preview: bool = False, reply_to: Optional[int] = None) -> dict:
    out: dict = {}
    chunks = _chunk(md_to_html(text))
    for i, chunk in enumerate(chunks):
        params: dict[str, Any] = {
            "chat_id": chat_id, "text": chunk, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": not preview},
        }
        if buttons and i == len(chunks) - 1:
            params["reply_markup"] = {"inline_keyboard": buttons}
        if reply_to and i == 0:
            params["reply_parameters"] = {"message_id": reply_to,
                                          "allow_sending_without_reply": True}
        out = call("sendMessage", **params)
        if not out.get("ok"):
            out = call("sendMessage", chat_id=chat_id, text=_strip_html(chunk))
    return out


def typing(chat_id, action="typing"):
    call("sendChatAction", chat_id=chat_id, action=action)


def _chunk(text: str) -> list[str]:
    if len(text) <= MAX_LEN:
        return [text]
    parts, buf = [], ""
    for line in text.split("\n"):
        if len(buf) + len(line) + 1 > MAX_LEN:
            parts.append(buf)
            buf = ""
        buf += line + "\n"
    if buf.strip():
        parts.append(buf)
    return parts


def _strip_html(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s))


_MD_TOKENS = re.compile(
    r"(?P<code>```.*?```|`[^`\n]+`)"
    r"|(?P<bold>\*\*[^*\n]+\*\*)"
    r"|(?P<italic>(?<![\w*])\*[^*\n]+\*(?![\w*])|(?<![\w_])_[^_\n]+_(?![\w_]))"
    r"|(?P<link>\[[^\]]+\]\([^)]+\))",
    re.S)


def md_to_html(md: str) -> str:
    """Markdown subset -> Telegram HTML. Safe: escapes everything it doesn't convert."""
    md = re.sub(r"^\s{0,3}#{1,6}\s*(.+)$", r"**\1**", md or "", flags=re.M)
    md = re.sub(r"^\s*[-*+]\s+", "• ", md, flags=re.M)
    md = re.sub(r"^\s*>\s?", "", md, flags=re.M)
    md = re.sub(r"^---+$", "──────────", md, flags=re.M)

    # quote=False: Telegram HTML only needs & < > escaped. Escaping quotes turns every
    # apostrophe in the user's own writing into &#x27; noise in the source.
    def esc(s: str) -> str:
        return html.escape(s, quote=False)

    out, pos = [], 0
    for m in _MD_TOKENS.finditer(md):
        out.append(esc(md[pos:m.start()]))
        if m.group("code"):
            t = m.group("code")
            if t.startswith("```"):
                inner = re.sub(r"^```[a-zA-Z]*\n?|```$", "", t)
                out.append(f"<pre>{esc(inner)}</pre>")
            else:
                out.append(f"<code>{esc(t[1:-1])}</code>")
        elif m.group("bold"):
            out.append(f"<b>{esc(m.group('bold')[2:-2])}</b>")
        elif m.group("italic"):
            out.append(f"<i>{esc(m.group('italic')[1:-1])}</i>")
        elif m.group("link"):
            lm = re.match(r"\[([^\]]+)\]\(([^)]+)\)", m.group("link"))
            out.append(f'<a href="{html.escape(lm.group(2), quote=True)}">'
                       f'{esc(lm.group(1))}</a>')
        pos = m.end()
    out.append(esc(md[pos:]))
    return "".join(out)


def download_file(file_id: str) -> tuple[bytes, str]:
    info = call("getFile", file_id=file_id)
    if not info.get("ok"):
        raise RuntimeError("getFile failed")
    path = info["result"]["file_path"]
    with httpx.Client(timeout=180) as c:
        r = c.get(f"{API}/file/bot{config.TELEGRAM_TOKEN}/{path}")
        r.raise_for_status()
        return r.content, path.rsplit("/", 1)[-1]


def set_webhook(base_url: str) -> dict:
    return call("setWebhook",
                url=f"{base_url.rstrip('/')}/tg/{config.TELEGRAM_SECRET}",
                secret_token=re.sub(r"[^A-Za-z0-9_-]", "", config.TELEGRAM_SECRET)[:256],
                allowed_updates=["message", "edited_message", "callback_query"],
                drop_pending_updates=False)


def set_commands() -> dict:
    cmds = [
        ("ask", "Ask your brain a question"),
        ("find", "Search your notes"),
        ("recall", "Resurface something you forgot"),
        ("today", "What you captured today"),
        ("week", "This week's digest"),
        ("themes", "What you keep thinking about"),
        ("write", "Turn notes into a draft"),
        ("related", "Connections for your last note"),
        ("star", "Star your last note"),
        ("todo", "Your open reminders"),
        ("stats", "Your brain by the numbers"),
        ("app", "Open the web app"),
        ("export", "Download everything"),
        ("undo", "Delete your last capture"),
        ("help", "How to use this"),
    ]
    return call("setMyCommands",
                commands=[{"command": c, "description": d} for c, d in cmds])


# ------------------------------------------------------------------ auth


def authorised(tg_id: str) -> bool:
    if config.ALLOWED_TELEGRAM_IDS:
        return str(tg_id) in config.ALLOWED_TELEGRAM_IDS
    existing = db.q1("SELECT telegram_id FROM users WHERE telegram_id IS NOT NULL ORDER BY id LIMIT 1")
    return existing is None or str(existing["telegram_id"]) == str(tg_id)


def magic_link(user_id: int) -> str:
    token = db.new_id(24)
    now = db.now()
    db.ex("INSERT INTO sessions(token,user_id,created_at,expires_at,label) VALUES(?,?,?,?,?)",
          (token, user_id, now, now + 90 * 86400, "telegram"))
    return f"{config.BASE_URL}/auth/{token}"


# ------------------------------------------------------------------ dispatch


HELP = """**Your brain, on speed dial.**

Just send me anything — a thought, a link, a voice note, a screenshot, a PDF.
I read it, title it, tag it, and connect it to what you already thought.

**Ask it back**
`/ask what did I think about pricing?`
Or just ask in plain English — I'll figure out if you're saving or asking.

**Find**
`/find auburn` · `/recall` (something you forgot) · `/today` · `/week`

**Make something out of it**
`/write post #startup` — blog post from a tag
`/write brief last 10` — project brief from your last 10 notes
`/write thread pricing` — social thread
Formats: post, essay, brief, deck, thread, memo, summary, outline

**Other**
`/themes` what you keep circling · `/related` · `/star` · `/todo`
`/stats` · `/app` web app · `/export` everything as Markdown · `/undo`

Tip: reply to any of my messages with a follow-up and I'll keep the thread."""


_turn = threading.local()


def handle_update(update: dict) -> None:
    if not db.claim_update(update.get("update_id")):
        return
    _turn.saved = False
    try:
        if "callback_query" in update:
            return _on_callback(update["callback_query"])
        if update.get("edited_message"):
            return _on_edit(update["edited_message"])
        msg = update.get("message")
        if msg:
            return _on_message(msg)
    except Exception:
        traceback.print_exc()
        chat = ((update.get("message") or {}).get("chat") or {}).get("id")
        if not chat:
            return
        if _turn.saved:
            send(chat, "Saved. Something broke after that, but your note is in. No need to resend.")
        else:
            send(chat, "Something broke on my side and nothing was saved. "
                       "Try sending it again.")


def _on_edit(msg: dict) -> None:
    """An edit never makes a second note. The note keeps the text as first sent."""
    chat_id = msg["chat"]["id"]
    if authorised(str(msg.get("from", {}).get("id", chat_id))):
        send(chat_id, "I kept the note as you first sent it. Edits don't change saved notes, "
                      "so send the new version as a new message if you want it saved too.",
             reply_to=msg.get("message_id"))


def _on_message(msg: dict) -> None:
    chat_id = msg["chat"]["id"]
    frm = msg.get("from", {})
    tg_id = str(frm.get("id", chat_id))

    if not authorised(tg_id):
        send(chat_id, "This brain is private. 🧠")
        return

    user = db.get_or_create_user(tg_id, frm.get("first_name") or frm.get("username") or "you")
    uid = user["id"]
    text = (msg.get("text") or msg.get("caption") or "").strip()

    if text.startswith("/"):
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        return _command(uid, chat_id, cmd, arg.strip(), msg)

    media = _extract_media(msg)
    if media:
        return _capture_media(uid, chat_id, msg, media, text)

    if not text:
        send(chat_id, "I didn't catch anything in that.")
        return

    # Plain text: capture, unless it's clearly a question about the archive
    has_notes = db.q1("SELECT 1 FROM notes WHERE user_id=? LIMIT 1", (uid,)) is not None
    if has_notes and len(text) < 240 and text.rstrip().endswith("?"):
        route = llm.route_query(text)
        if route.get("intent") == "ask" and float(route.get("confidence", 0)) >= 0.6:
            return _do_ask(uid, chat_id, text)

    _capture_text(uid, chat_id, text, msg)


def _extract_media(msg: dict) -> Optional[dict]:
    if msg.get("photo"):
        best = sorted(msg["photo"], key=lambda p: p.get("file_size", 0))[-1]
        return {"file_id": best["file_id"], "mime": "image/jpeg", "name": "photo.jpg",
                "kind": "image"}
    for key, mime, name in (("voice", "audio/ogg", "voice.ogg"),
                            ("audio", "audio/mpeg", "audio.mp3"),
                            ("video_note", "video/mp4", "note.mp4")):
        if msg.get(key):
            f = msg[key]
            return {"file_id": f["file_id"], "mime": f.get("mime_type") or mime,
                    "name": f.get("file_name") or name, "kind": "voice"}
    if msg.get("document"):
        d = msg["document"]
        return {"file_id": d["file_id"], "mime": d.get("mime_type") or "",
                "name": d.get("file_name") or "file", "kind": "doc"}
    return None


def _capture_media(uid: int, chat_id: int, msg: dict, media: dict, caption: str) -> None:
    typing(chat_id, "upload_document" if media["kind"] == "doc" else "typing")
    try:
        data, fname = download_file(media["file_id"])
    except Exception as e:
        send(chat_id, f"Couldn't download that file ({e.__class__.__name__}).")
        return
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        send(chat_id, f"That's over {config.MAX_UPLOAD_MB}MB — too big for me to process.")
        return
    note = ingest.capture(uid, kind=media["kind"], source="telegram",
                          file_bytes=data, file_name=media.get("name") or fname,
                          mime=media["mime"], caption=caption,
                          meta={"chat_id": chat_id, "message_id": msg.get("message_id")})
    _turn.saved = True
    send(chat_id, _saved_card(note), buttons=_note_buttons(note["id"]),
         reply_to=msg.get("message_id"))


def _capture_text(uid: int, chat_id: int, text: str, msg: dict) -> None:
    typing(chat_id)
    meta = {"chat_id": chat_id, "message_id": msg.get("message_id")}
    fwd = msg.get("forward_origin") or {}
    if fwd:
        meta["forwarded_from"] = (fwd.get("sender_user", {}).get("first_name")
                                  or fwd.get("chat", {}).get("title")
                                  or fwd.get("sender_user_name") or "somewhere")
    note = ingest.capture(uid, text=text, source="telegram", meta=meta)
    _turn.saved = True
    send(chat_id, _saved_card(note), buttons=_note_buttons(note["id"]))


ICON = {"note": "📝", "idea": "💡", "task": "✅", "question": "❓", "quote": "❝",
        "link": "🔗", "reference": "📚", "feeling": "🫀", "decision": "⚖️",
        "image": "🖼", "voice": "🎙", "doc": "📄"}


def _saved_card(note: dict) -> str:
    extra = note.get("_extra", {})
    lines = [f"{ICON.get(note['kind'],'📝')} **{note['title']}**"]
    if extra.get("enrich_failed"):
        lines.append("_Saved as you sent it. I couldn't finish tagging it._")
    if note.get("summary"):
        lines.append(note["summary"])
    if extra.get("media") == "audio" and extra.get("transcribed"):
        body = (note.get("body") or "").strip()
        lines.append(f"_“{body[:280]}{'…' if len(body) > 280 else ''}”_")
    if note.get("tags"):
        lines.append(" ".join(f"#{t}" for t in note["tags"]))
    exp = (note.get("meta") or {}).get("expansion")
    if exp:
        lines.append(f"→ _{exp}_")
    if extra.get("reminder"):
        lines.append(f"⏰ I'll remind you: {extra['reminder']['at']}")
    conns = extra.get("connections") or []
    if conns:
        lines.append("🔗 Connects to: " + " · ".join(
            f"“{c['title'][:38]}” ({c['ago']})" for c in conns[:2]))
    return "\n".join(lines)


def _note_buttons(note_id: int) -> list:
    return [[
        {"text": "⭐", "callback_data": f"star:{note_id}"},
        {"text": "🔗 Related", "callback_data": f"rel:{note_id}"},
        {"text": "✍️ Expand", "callback_data": f"exp:{note_id}"},
        {"text": "🗑", "callback_data": f"del:{note_id}"},
    ]]


# ------------------------------------------------------------------ commands


def _command(uid: int, chat_id: int, cmd: str, arg: str, msg: dict) -> None:
    if cmd in ("/start", "/help"):
        url = magic_link(uid)
        send(chat_id, HELP + f"\n\n[Open your web app]({url})", preview=False)
        set_commands()
        return

    if cmd == "/ask":
        if not arg:
            send(chat_id, "Ask me something. `/ask what have I said about X`")
            return
        return _do_ask(uid, chat_id, arg)

    if cmd in ("/find", "/search", "/s"):
        if not arg:
            send(chat_id, "`/find <anything>`")
            return
        typing(chat_id)
        hits = search.hybrid(uid, arg, limit=8, include_archived=True)
        if not hits:
            send(chat_id, f"Nothing for “{arg}”.")
            return
        send(chat_id, f"**{len(hits)} matches for “{arg}”**\n\n" + _list(hits),
             buttons=[[{"text": "Ask about these instead",
                        "callback_data": f"ask:{arg[:50]}"}]])
        return

    if cmd == "/recall":
        typing(chat_id)
        picks = brain.on_this_day(uid) or brain.resurface(uid, 2)
        if not picks:
            send(chat_id, "Nothing old enough to resurface yet. Give it a few weeks.")
            return
        for p in picks:
            age = p.get("age_days")
            head = f"🕰 **{p['ago']}** you wrote:" if not age else \
                   f"🕰 **{age} days ago** you wrote:"
            body = (p.get("body") or "")[:600]
            send(chat_id, f"{head}\n\n**{p['title']}**\n{body}",
                 buttons=_note_buttons(p["id"]))
        return

    if cmd in ("/today", "/yesterday", "/week", "/month"):
        days = {"/today": 1, "/yesterday": 2, "/week": 7, "/month": 30}[cmd]
        since = db.now() - days * 86400
        rows = db.q("SELECT * FROM notes WHERE user_id=? AND created_at>=? "
                    "ORDER BY created_at DESC", (uid, since))
        if not rows:
            send(chat_id, "Nothing captured in that window.")
            return
        notes = [search._pack(r, 1.0) for r in rows]
        header = f"**{len(notes)} notes — {cmd[1:]}**\n\n"
        if cmd in ("/week", "/month") and llm.available():
            typing(chat_id)
            d = brain.weekly_digest(uid, days)
            if d:
                send(chat_id, f"**Your {cmd[1:]}**\n\n{d['content']}")
                return
        send(chat_id, header + _list(notes[:25]))
        return

    if cmd == "/themes":
        th = brain.themes(uid)
        if not th:
            send(chat_id, "No themes yet — capture a few more thoughts.")
            return
        emoji = {"hot": "🔥", "steady": "•", "cooling": "🌙"}
        lines = [f"{emoji[t['state']]} **{t['tag']}** — {t['count']} notes, last {t['last']}"
                 for t in th]
        send(chat_id, "**What you keep coming back to**\n\n" + "\n".join(lines))
        return

    if cmd == "/write":
        if not arg:
            send(chat_id, "`/write post #tag` · `/write brief last 10` · "
                          "`/write thread <topic>`\nFormats: "
                          + ", ".join(llm.FORMATS))
            return
        parts = arg.split(None, 1)
        kind = parts[0].lower()
        if kind not in llm.FORMATS:
            kind, selector = "summary", arg
        else:
            selector = parts[1] if len(parts) > 1 else "last 15"
        typing(chat_id)
        send(chat_id, f"Pulling your notes on “{selector}” and writing a {kind}…")
        res = brain.write(uid, kind, selector)
        if res.get("error"):
            send(chat_id, res["error"])
            return
        send(chat_id, res["content"])
        used = ", ".join(str(u["id"]) for u in res["used"][:12])
        send(chat_id, f"_Built from {len(res['used'])} notes (#{used})._",
             buttons=[[{"text": "📄 Download as file", "callback_data": f"dl:{res['id']}"}]])
        return

    if cmd in ("/related", "/rel"):
        last = db.q1("SELECT id FROM notes WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,))
        if not last:
            send(chat_id, "No notes yet.")
            return
        return _show_related(uid, chat_id, last["id"])

    if cmd == "/star":
        last = db.q1("SELECT id,title FROM notes WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,))
        if not last:
            send(chat_id, "No notes yet.")
            return
        db.star_note(uid, last["id"])
        send(chat_id, f"⭐ Starred: {last['title']}")
        return

    if cmd == "/undo":
        last = db.q1("SELECT id,title FROM notes WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,))
        if not last:
            send(chat_id, "Nothing to undo.")
            return
        db.delete_note(uid, last["id"])
        send(chat_id, f"🗑 Deleted: {last['title']}")
        return

    if cmd in ("/todo", "/reminders"):
        rows = db.q("SELECT * FROM reminders WHERE user_id=? AND done=0 ORDER BY due_at", (uid,))
        if not rows:
            send(chat_id, "No open reminders. Say things like “remind me Friday to call the bank”.")
            return
        import datetime as _dt
        lines = [f"⏰ {_dt.datetime.fromtimestamp(r['due_at']):%a %b %d, %I:%M %p} — {r['text']}"
                 for r in rows]
        send(chat_id, "**Open reminders**\n\n" + "\n".join(lines))
        return

    if cmd == "/stats":
        s = brain.stats(uid)
        kinds = " · ".join(f"{ICON.get(k,'•')} {v}" for k, v in list(s["kinds"].items())[:7])
        week_line = f"📈 {s['week']} this week"
        if s.get("guilt_mechanics", config.GUILT_MECHANICS):
            week_line += f" · 🔥 {s['streak']}-day streak"
        send(chat_id,
             f"**Your brain**\n\n"
             f"🧠 {s['total']} notes since {s['since'] or 'today'}\n"
             f"{week_line}\n"
             f"🏷 {s['tags']} tags · 🔗 {s['connections']} connections · ⭐ {s['starred']} starred\n"
             f"{kinds}\n\n_index: {s['embeddings']}_")
        return

    if cmd in ("/app", "/login", "/web"):
        url = magic_link(uid)
        send(chat_id,
             f"Open {config.APP_NAME} in **Safari** (not inside Telegram):\n\n"
             f"{url}\n\n"
             f"_Tap the link → ··· → Open in Safari. "
             f"Bookmark it after you're in. Link works 90 days._",
             preview=False)
        return

    if cmd == "/export":
        typing(chat_id, "upload_document")
        data = brain.export_markdown(uid)
        call("sendDocument", chat_id=chat_id,
             caption="Everything you've ever saved. Drop the folder straight into Obsidian.",
             _files={"document": ("synapse-export.zip", data, "application/zip")})
        return

    send(chat_id, "Unknown command. /help for the list.")


def _do_ask(uid: int, chat_id: int, question: str) -> None:
    typing(chat_id)
    res = brain.ask(uid, question)
    text = res["answer"]
    cites = res["citations"]
    if cites:
        used = sorted({int(n) for n in re.findall(r"\[(\d+)\]", text)})
        shown = [c for c in cites if c["n"] in used] or cites[:3]
        text += "\n\n" + "\n".join(
            f"[{c['n']}] {ICON.get(c['kind'],'•')} {c['title']} — {c['ago']}" for c in shown)
    buttons = [[{"text": "✍️ Write this up", "callback_data": f"wr:{question[:48]}"}]]
    send(chat_id, text, buttons=buttons)


def _list(notes: list[dict]) -> str:
    out = []
    for n in notes:
        tags = " ".join(f"#{t}" for t in (n.get("tags") or [])[:3])
        out.append(f"{ICON.get(n['kind'],'📝')} **{n['title']}**\n"
                   f"   _{n['ago']}_ {tags}")
    return "\n".join(out)


def _show_related(uid: int, chat_id: int, note_id: int) -> None:
    note = db.q1("SELECT * FROM notes WHERE id=? AND user_id=?", (note_id, uid))
    if not note:
        send(chat_id, "Gone.")
        return
    rel = search.similar_to(note_id, uid, limit=5)
    if not rel:
        send(chat_id, "No connections yet — this thought is an island so far.")
        return
    lines = [f"**Connected to “{note['title']}”**", ""]
    for r in rel:
        lines.append(f"{ICON.get(r['kind'],'📝')} **{r['title']}** — _{r['ago']}_")
        lines.append(f"   {(r.get('summary') or (r.get('body') or ''))[:120]}")
    send(chat_id, "\n".join(lines))


# ------------------------------------------------------------------ callbacks


def _on_callback(cq: dict) -> None:
    data = cq.get("data", "")
    chat_id = cq["message"]["chat"]["id"]
    tg_id = str(cq["from"]["id"])
    if not authorised(tg_id):
        call("answerCallbackQuery", callback_query_id=cq["id"], text="Private.")
        return
    user = db.get_or_create_user(tg_id)
    uid = user["id"]
    action, _, payload = data.partition(":")

    def ack(text=""):
        call("answerCallbackQuery", callback_query_id=cq["id"], text=text)

    if action == "star":
        try:
            nid = int(payload)
        except (TypeError, ValueError):
            ack("Gone")
            return
        new = db.toggle_star(uid, nid)
        if new is None:
            ack("Gone")
            return
        ack("Starred ⭐" if new else "Unstarred")
        return
    if action == "rel":
        ack()
        return _show_related(uid, chat_id, int(payload))
    if action == "del":
        try:
            nid = int(payload)
        except (TypeError, ValueError):
            ack("Gone")
            return
        if not db.delete_note(uid, nid):
            ack("Gone")
            return
        ack("Deleted")
        call("editMessageText", chat_id=chat_id, message_id=cq["message"]["message_id"],
             text="🗑 deleted")
        return
    if action == "exp":
        note = db.q1("SELECT * FROM notes WHERE id=? AND user_id=?", (payload, uid))
        if not note:
            ack("Gone")
            return
        ack("Thinking…")
        typing(chat_id)
        if not llm.available():
            send(chat_id, "Needs ANTHROPIC_API_KEY.")
            return
        rel = search.similar_to(int(payload), uid, limit=4)
        ctx = "\n\n".join(f"- {r['title']}: {(r.get('body') or '')[:400]}" for r in rel)
        out = llm.complete(
            f"Their note:\n{note['title']}\n{note['body'][:3000]}\n\n"
            + (f"Related things they've written:\n{ctx}\n\n" if ctx else "")
            + "Push this thought forward. Give: one sharp implication they may not have seen, "
              "one concrete next action, and one honest objection. Under 140 words, no headers, "
              "no flattery, second person.",
            model=config.MODEL_SMART, max_tokens=500, temperature=0.7)
        send(chat_id, f"**Pushing on “{note['title']}”**\n\n{out}")
        return
    if action == "done":
        db.ex("UPDATE reminders SET done=1 WHERE id=? AND user_id=?", (payload, uid))
        ack("Done ✅")
        call("editMessageReplyMarkup", chat_id=chat_id,
             message_id=cq["message"]["message_id"], reply_markup={"inline_keyboard": []})
        return
    if action == "ask":
        ack()
        return _do_ask(uid, chat_id, payload)
    if action == "wr":
        ack("Writing…")
        typing(chat_id)
        res = brain.write(uid, "summary", payload)
        send(chat_id, res.get("content") or res.get("error", "Couldn't write that."))
        return
    if action == "dl":
        out = db.q1("SELECT * FROM outputs WHERE id=? AND user_id=?", (payload, uid))
        if not out:
            ack("Gone")
            return
        ack()
        fname = re.sub(r"[^A-Za-z0-9]+", "-", out["title"] or out["kind"]).strip("-")[:60]
        call("sendDocument", chat_id=chat_id,
             _files={"document": (f"{fname}.md", out["content"].encode(), "text/markdown")})
        return
    ack()
