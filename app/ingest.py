"""The capture pipeline. Send it anything; it becomes a searchable, tagged note.

text / links / voice notes / photos / screenshots / PDFs / documents -> notes
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import mimetypes
import re
import traceback
from pathlib import Path
from typing import Optional

import httpx

from . import config, db, embeddings, llm, search

URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# --------------------------------------------------------------- main entry


def capture(
    user_id: int,
    text: str = "",
    kind: str = "note",
    source: str = "telegram",
    source_url: str = "",
    meta: Optional[dict] = None,
    file_bytes: Optional[bytes] = None,
    file_name: str = "",
    mime: str = "",
    caption: str = "",
    enrich: bool = True,
) -> dict:
    """Ingest one item and return the created note (as a dict), plus `_extra` hints.

    The raw item is saved before any slow step (page fetch, vision, transcription, LLM).
    If a later step fails, the raw note stays and `_extra["enrich_failed"]` is set.
    """
    meta = dict(meta or {})
    raw = (text or "").strip()
    stored_path = None
    if file_bytes:
        stored_path = _store_file(file_bytes, file_name or "upload.bin")
        mime = mime or mimetypes.guess_type(file_name or "")[0] or "application/octet-stream"
        meta["file"] = {"name": file_name, "mime": mime, "bytes": len(file_bytes)}
    raw_body = raw or caption or (f"[file: {file_name}]" if file_bytes else "") or "(empty)"

    now = db.now()
    cur = db.ex(
        """INSERT INTO notes(user_id, kind, title, body, summary, source_url, source, meta,
                             created_at, updated_at, mood, share_id)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (user_id, kind, llm._fallback_title(raw_body)[:200], raw_body, None, source_url or None,
         source, json.dumps(meta), now, now, None, None))  # private by default; share via POST /api/notes/<id>/share
    note_id = cur.lastrowid
    if stored_path:
        db.ex("INSERT INTO files(note_id, path, mime, bytes, orig_name, created_at) "
              "VALUES(?,?,?,?,?,?)",
              (note_id, str(stored_path), mime, len(file_bytes or b""), file_name, now))

    extras: dict = {}
    tag_names: list[str] = []
    try:
        tag_names = _enrich_saved(note_id, user_id, raw, kind, source_url, meta, file_bytes,
                                  file_name, mime, caption, enrich, extras)
    except Exception:
        traceback.print_exc()
        extras["enrich_failed"] = True
        if not db.q1("SELECT 1 FROM fts_map WHERE note_id=?", (note_id,)):
            try:
                row = db.q1("SELECT title, body FROM notes WHERE id=?", (note_id,))
                db.fts_index(note_id, row["title"], row["body"], "")
            except Exception:
                traceback.print_exc()

    row = db.q1("SELECT * FROM notes WHERE id=?", (note_id,))
    out = search._pack(row, 1.0, tag_names)
    out["_extra"] = extras
    return out


def _enrich_saved(note_id: int, user_id: int, body: str, kind: str, source_url: str,
                  meta: dict, file_bytes: Optional[bytes], file_name: str, mime: str,
                  caption: str, enrich: bool, extras: dict) -> list[str]:
    """Turn the saved raw note into the finished one. Returns its tag names."""
    # 1. Media -> text
    if file_bytes:
        if mime.startswith("image/"):
            kind = "image"
            extracted = _read_image(file_bytes, mime, caption)
            body = _join(caption, extracted)
            extras["media"] = "image"
        elif mime.startswith("audio/") or mime in ("application/ogg", "video/mp4"):
            kind = "voice"
            transcript = _transcribe(file_bytes, file_name or "audio.ogg", mime)
            body = _join(caption, transcript)
            extras["media"] = "audio"
            extras["transcribed"] = bool(transcript and not transcript.startswith("["))
        elif mime == "application/pdf" or (file_name or "").lower().endswith(".pdf"):
            kind = "doc"
            body = _join(caption, _read_pdf(file_bytes))
            extras["media"] = "pdf"
        else:
            kind = "doc"
            try:
                body = _join(caption, file_bytes.decode("utf-8", errors="replace")[:60000])
            except Exception:
                body = caption or f"[file: {file_name}]"
            extras["media"] = "file"

    # 2. Bare URL -> fetch and read the page
    urls = URL_RE.findall(body)
    if urls and not file_bytes:
        primary = urls[0]
        stripped = URL_RE.sub("", body).strip()
        page = _fetch_page(primary)
        if page:
            source_url = source_url or primary
            kind = "link"
            meta["link"] = {k: page.get(k) for k in ("title", "site", "author", "published")}
            note_text = page.get("text", "")
            body = _join(stripped, f"# {page.get('title','')}\n{page.get('site','')}\n\n{note_text}")
            extras["media"] = "link"
            extras["link_title"] = page.get("title")
        elif len(stripped) < 3:
            kind = "link"
            source_url = source_url or primary
    meta.setdefault("urls", urls[:5])

    if not body.strip():
        body = caption or "(empty)"

    # 3. Enrich
    info = llm.enrich(body, kind=kind, source_url=source_url) if enrich else \
        llm._enrich_fallback(body, kind)
    title = (info.get("title") or llm._fallback_title(body))[:200]
    summary = info.get("summary")
    if info.get("kind") in ("note", "idea", "task", "question", "quote", "link",
                            "reference", "feeling", "decision") and kind == "note":
        kind = info["kind"]
    if info.get("entities"):
        meta["entities"] = info["entities"][:12]
    if info.get("expansion"):
        meta["expansion"] = info["expansion"]

    # 4. Persist the finished note over the raw one
    now = db.now()
    db.ex("UPDATE notes SET kind=?, title=?, body=?, summary=?, source_url=?, meta=?, "
          "updated_at=?, mood=? WHERE id=?",
          (kind, title, body, summary, source_url or None, json.dumps(meta), now,
           info.get("mood"), note_id))
    tag_names = db.set_note_tags(note_id, user_id, info.get("tags") or [])
    db.fts_index(note_id, title, body, " ".join(tag_names))

    # 5. Embed
    try:
        vec = embeddings.embed_one(f"{title}\n{summary or ''}\n{body[:6000]}")
        db.ex("UPDATE notes SET embedding=?, embed_model=? WHERE id=?",
              (db.vec_to_blob(vec), embeddings.model_name(), note_id))
    except Exception:
        pass

    # 6. Reminder extraction
    rem = info.get("reminder")
    if isinstance(rem, dict) and rem.get("when"):
        due = parse_when(rem["when"])
        if due:
            db.ex("INSERT INTO reminders(user_id, note_id, text, due_at, created_at) "
                  "VALUES(?,?,?,?,?)",
                  (user_id, note_id, rem.get("text") or title, due, now))
            extras["reminder"] = {"text": rem.get("text") or title,
                                  "at": dt.datetime.fromtimestamp(due).strftime("%a %b %d, %I:%M %p")}

    # 7. Auto-connect to what they already thought
    extras["connections"] = autolink(note_id, user_id)
    return tag_names


def _join(*parts: str) -> str:
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def _store_file(data: bytes, name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[-80:] or "file.bin"
    path = config.FILES_DIR / f"{db.new_id(8)}_{safe}"
    path.write_bytes(data)
    return path


# --------------------------------------------------------------- media readers


def _read_image(data: bytes, mime: str, caption: str = "") -> str:
    if not llm.available():
        return "[image saved — set ANTHROPIC_API_KEY to auto-read images]"
    try:
        payload, media_type = _prep_image(data, mime)
        return llm.describe_image(payload, media_type, caption)
    except Exception as e:
        return f"[image saved — could not read it: {e.__class__.__name__}]"


def _prep_image(data: bytes, mime: str) -> tuple[str, str]:
    """Downscale big images so vision calls stay fast and cheap."""
    media_type = mime if mime in ("image/jpeg", "image/png", "image/gif", "image/webp") else "image/jpeg"
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        im.load()
        if max(im.size) > 1568 or len(data) > 3_500_000:
            im.thumbnail((1568, 1568))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, format="JPEG", quality=85)
            return base64.b64encode(buf.getvalue()).decode(), "image/jpeg"
    except Exception:
        pass
    return base64.b64encode(data).decode(), media_type


def _read_pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        pages = []
        for i, p in enumerate(reader.pages[:60]):
            try:
                t = p.extract_text() or ""
            except Exception:
                t = ""
            if t.strip():
                pages.append(t.strip())
        text = "\n\n".join(pages).strip()
        if len(text) < 40:
            return "[PDF saved — it looks scanned, no extractable text layer]"
        return text[:80000]
    except Exception as e:
        return f"[PDF saved — could not extract text: {e.__class__.__name__}]"


def _transcribe(data: bytes, name: str, mime: str) -> str:
    if config.TRANSCRIBE == "off":
        return "[voice note saved — transcription disabled]"
    if not config.OPENAI_API_KEY:
        return ("[voice note saved — add OPENAI_API_KEY to auto-transcribe. "
                "The audio file is attached to this note.]")
    try:
        files = {"file": (name or "audio.ogg", data, mime or "audio/ogg")}
        with httpx.Client(timeout=180) as c:
            r = c.post("https://api.openai.com/v1/audio/transcriptions",
                       headers={"Authorization": f"Bearer {config.OPENAI_API_KEY}"},
                       data={"model": config.WHISPER_MODEL}, files=files)
            r.raise_for_status()
            return (r.json().get("text") or "").strip()
    except Exception as e:
        return f"[voice note saved — transcription failed: {e.__class__.__name__}]"


def _fetch_page(url: str) -> Optional[dict]:
    try:
        with httpx.Client(timeout=25, follow_redirects=True,
                          headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}) as c:
            r = c.get(url)
            ct = r.headers.get("content-type", "")
            if r.status_code >= 400:
                return None
            if "application/pdf" in ct:
                return {"title": url.rsplit("/", 1)[-1], "site": _host(url),
                        "text": _read_pdf(r.content)}
            if "text/html" not in ct and "xml" not in ct:
                return None
            return _extract_html(r.text, url)
    except Exception:
        return None


def _host(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url)
    return m.group(1).replace("www.", "") if m else ""


def _extract_html(html: str, url: str) -> dict:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for bad in soup(["script", "style", "nav", "footer", "header", "aside", "form",
                     "noscript", "iframe", "svg", "button"]):
        bad.decompose()

    def meta(*names):
        for n in names:
            el = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
            if el and el.get("content"):
                return el["content"].strip()
        return ""

    title = meta("og:title", "twitter:title") or (soup.title.get_text(strip=True) if soup.title else "")
    desc = meta("og:description", "description", "twitter:description")
    author = meta("author", "article:author")
    published = meta("article:published_time", "og:updated_time", "date")

    # crude readability: densest <article>/<main>, else all <p>
    node = soup.find("article") or soup.find("main") or soup.body or soup
    paras = [p.get_text(" ", strip=True) for p in node.find_all(["p", "li", "h2", "h3", "blockquote"])]
    paras = [p for p in paras if len(p) > 35]
    text = "\n\n".join(paras)
    if len(text) < 200:
        text = re.sub(r"\n{3,}", "\n\n", (soup.body or soup).get_text("\n", strip=True))
    if desc and desc not in text:
        text = desc + "\n\n" + text
    return {"title": title or url, "site": _host(url), "author": author,
            "published": published, "text": text[:60000]}


# --------------------------------------------------------------- connections


def autolink(note_id: int, user_id: int, top: int = 3) -> list[dict]:
    """Link a new note to what it resembles. Returns the strongest connections."""
    try:
        neighbours = search.similar_to(note_id, user_id, limit=top,
                                       min_score=config.AUTOLINK_THRESHOLD)
    except Exception:
        return []
    out = []
    now = db.now()
    for n in neighbours:
        a, b = sorted((note_id, n["id"]))
        db.ex("INSERT OR REPLACE INTO connections(a_id,b_id,score,reason,created_at) "
              "VALUES(?,?,?,?,?)", (a, b, n["score"], None, now))
        out.append({"id": n["id"], "title": n["title"], "score": n["score"], "ago": n["ago"]})
    return out


# --------------------------------------------------------------- time parsing

_UNITS = {"min": 60, "minute": 60, "minutes": 60, "hour": 3600, "hours": 3600, "hr": 3600,
          "day": 86400, "days": 86400, "week": 604800, "weeks": 604800,
          "month": 2592000, "months": 2592000, "year": 31536000, "years": 31536000}
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def parse_when(phrase: str, base: Optional[dt.datetime] = None) -> Optional[float]:
    """Best-effort natural-language time -> unix timestamp."""
    if not phrase:
        return None
    s = phrase.strip().lower()
    now = base or dt.datetime.now()

    m = re.search(r"in\s+(\d+)\s*(min|minute|minutes|hour|hours|hr|day|days|week|weeks|month|months|year|years)", s)
    if m:
        return (now + dt.timedelta(seconds=int(m.group(1)) * _UNITS[m.group(2)])).timestamp()

    hour, minute = 9, 0
    tm = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)", s)
    if tm:
        hour = int(tm.group(1)) % 12 + (12 if tm.group(3) == "pm" else 0)
        minute = int(tm.group(2) or 0)
    elif "tonight" in s or "evening" in s:
        hour = 19
    elif "afternoon" in s:
        hour = 14
    elif "morning" in s:
        hour = 8

    def at(d: dt.datetime) -> float:
        return d.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()

    if "tomorrow" in s:
        return at(now + dt.timedelta(days=1))
    if "tonight" in s or "today" in s or "later" in s:
        t = at(now)
        return t if t > now.timestamp() else (now + dt.timedelta(hours=3)).timestamp()
    if "next week" in s:
        return at(now + dt.timedelta(days=7))
    if "next month" in s:
        return at(now + dt.timedelta(days=30))
    if "weekend" in s:
        delta = (5 - now.weekday()) % 7 or 7
        return at(now + dt.timedelta(days=delta))

    for i, wd in enumerate(_WEEKDAYS):
        if wd in s:
            delta = (i - now.weekday()) % 7
            if delta == 0 or "next" in s:
                delta = delta or 7
                if "next" in s and delta < 7:
                    delta += 7
            return at(now + dt.timedelta(days=delta))

    try:
        from dateutil import parser as dparser
        d = dparser.parse(phrase, fuzzy=True, default=now.replace(hour=hour, minute=minute,
                                                                 second=0, microsecond=0))
        if d.timestamp() > now.timestamp():
            return d.timestamp()
    except Exception:
        pass
    return None
