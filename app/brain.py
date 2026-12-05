"""Higher-order operations over the archive: ask, write, themes, resurface, stats."""
from __future__ import annotations

import collections
import datetime as dt
import json
import math
import re
from typing import Optional

import numpy as np

from . import config, db, embeddings, llm, search


# ------------------------------------------------------------------ ask


def ask(user_id: int, question: str, thread: str = "default", k: int = 10,
        remember: bool = True) -> dict:
    hits = search.hybrid(user_id, question, limit=k, include_archived=True)
    history = []
    if remember:
        rows = db.q("SELECT role, content FROM chats WHERE user_id=? AND thread=? "
                    "ORDER BY id DESC LIMIT 6", (user_id, thread))
        history = [dict(r) for r in reversed(rows)]

    if llm.available():
        text = llm.answer(question, hits, history)
    else:
        text = _offline_answer(question, hits)

    cites = [{"n": i, "id": h["id"], "title": h["title"], "ago": h["ago"],
              "when": h["when"], "kind": h["kind"]} for i, h in enumerate(hits, 1)]
    if remember:
        now = db.now()
        db.ex("INSERT INTO chats(user_id,thread,role,content,citations,created_at) "
              "VALUES(?,?,?,?,?,?)", (user_id, thread, "user", question, "[]", now))
        db.ex("INSERT INTO chats(user_id,thread,role,content,citations,created_at) "
              "VALUES(?,?,?,?,?,?)", (user_id, thread, "assistant", text,
                                      json.dumps(cites), now + 0.001))
    return {"answer": text, "citations": cites, "notes": hits}


def _offline_answer(question: str, hits: list[dict]) -> str:
    if not hits:
        return "Nothing matches that yet."
    lines = ["(No ANTHROPIC_API_KEY set — showing raw matches instead of a synthesized answer.)", ""]
    for i, h in enumerate(hits[:6], 1):
        snippet = re.sub(r"\s+", " ", h.get("body") or "")[:220]
        lines.append(f"[{i}] {h['title']} — {h['ago']}\n    {snippet}")
    return "\n".join(lines)


# ------------------------------------------------------------------ write


def gather(user_id: int, selector: str, limit: int = 25) -> list[dict]:
    """Resolve a selector into notes.

    Accepts: '#tag', 'ids:1,2,3', 'last N', 'starred', 'this week', or free text.
    """
    s = (selector or "").strip()
    low = s.lower()

    if low.startswith("ids:"):
        ids = [int(x) for x in re.findall(r"\d+", s)]
        if not ids:
            return []
        place = ",".join("?" * len(ids))
        rows = db.q(f"SELECT * FROM notes WHERE user_id=? AND id IN ({place})", [user_id, *ids])
        return [search._pack(r, 1.0) for r in rows]

    if low.startswith("#"):
        tag = low.lstrip("#").strip()
        rows = db.q(
            "SELECT n.* FROM notes n JOIN note_tags nt ON nt.note_id=n.id "
            "JOIN tags t ON t.id=nt.tag_id WHERE n.user_id=? AND t.name=? "
            "ORDER BY n.created_at DESC LIMIT ?", (user_id, tag, limit))
        return [search._pack(r, 1.0) for r in rows]

    m = re.match(r"last\s+(\d+)", low)
    if m:
        rows = db.q("SELECT * FROM notes WHERE user_id=? AND archived=0 "
                    "ORDER BY created_at DESC LIMIT ?", (user_id, int(m.group(1))))
        return [search._pack(r, 1.0) for r in rows]

    if low in ("starred", "favorites", "favourites"):
        rows = db.q("SELECT * FROM notes WHERE user_id=? AND starred=1 "
                    "ORDER BY created_at DESC LIMIT ?", (user_id, limit))
        return [search._pack(r, 1.0) for r in rows]

    for phrase, days in (("today", 1), ("this week", 7), ("this month", 30),
                         ("last week", 14), ("this year", 365)):
        if low == phrase:
            since = db.now() - days * 86400
            rows = db.q("SELECT * FROM notes WHERE user_id=? AND created_at>=? "
                        "ORDER BY created_at DESC LIMIT ?", (user_id, since, limit))
            return [search._pack(r, 1.0) for r in rows]

    return search.hybrid(user_id, s, limit=limit, include_archived=True)


def write(user_id: int, kind: str, selector: str, instruction: str = "",
          limit: int = 25) -> dict:
    notes = gather(user_id, selector, limit)
    if not notes:
        return {"error": f"No notes matched “{selector}”."}
    if not llm.available():
        return {"error": "Writing needs ANTHROPIC_API_KEY."}
    content = llm.write_output(kind, notes, instruction)
    title = _first_heading(content) or f"{kind.title()} — {selector}"
    cur = db.ex(
        "INSERT INTO outputs(user_id,kind,title,content,prompt,note_ids,share_id,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (user_id, kind, title[:200], content, f"{selector} :: {instruction}",
         json.dumps([n["id"] for n in notes]), None, db.now()))  # private until shared
    return {"id": cur.lastrowid, "kind": kind, "title": title, "content": content,
            "used": [{"id": n["id"], "title": n["title"]} for n in notes]}


def _first_heading(md: str) -> str:
    for line in md.splitlines():
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip()
        if line and not line.startswith(("*", "-", ">")):
            return line[:90]
    return ""


# ------------------------------------------------------------------ themes


HOT_WINDOW = 30 * 86400      # "recent"
PRIOR_WINDOW = 90 * 86400    # the 90 days before that, for the baseline rate


def themes(user_id: int, top: int = 12, days: int = 365) -> list[dict]:
    """Tag clusters with momentum: what you're thinking about, and what's heating up.

    A verdict has to earn itself. Comparing a 30-day rate against the preceding
    90-day rate — with a minimum evidence bar — means most tags come back "steady",
    which is what makes 'hot' worth reading. (An earlier version compared against a
    lifetime average and labelled two thirds of all tags, which told you nothing.)
    """
    now = db.now()
    since = now - days * 86400
    hot_cut = now - HOT_WINDOW
    prior_cut = hot_cut - PRIOR_WINDOW
    rows = db.q(
        """SELECT t.id, t.name, t.kind, COUNT(*) n,
                  MAX(o.created_at) last_at, MIN(o.created_at) first_at,
                  SUM(CASE WHEN o.created_at >= ? THEN 1 ELSE 0 END) recent,
                  SUM(CASE WHEN o.created_at >= ? AND o.created_at < ? THEN 1 ELSE 0 END) prior
           FROM tags t
           JOIN note_tags nt ON nt.tag_id = t.id
           JOIN notes o ON o.id = nt.note_id
           WHERE t.user_id=? AND o.archived=0 AND o.created_at >= ?
           GROUP BY t.id ORDER BY n DESC LIMIT ?""",
        (hot_cut, prior_cut, hot_cut, user_id, since, top))

    out = []
    for r in rows:
        recent, prior, total = r["recent"], r["prior"], r["n"]
        recent_rate = recent / (HOT_WINDOW / 86400)
        prior_rate = prior / (PRIOR_WINDOW / 86400)
        state, momentum = "steady", 0.0
        if total >= 3:
            if prior_rate > 0:
                momentum = (recent_rate - prior_rate) / prior_rate
            elif recent >= 2:
                momentum = 1.0
            if recent >= 2 and recent_rate >= 2 * prior_rate:
                state = "hot"
            elif prior >= 3 and recent == 0:
                state = "cooling"
        out.append({
            "tag": r["name"], "kind": r["kind"], "count": total,
            "recent": recent, "prior": prior,
            "last": search.human_ago(r["last_at"]),
            "momentum": round(float(momentum), 2), "state": state,
        })
    return out


def constellation(user_id: int, limit: int = 120) -> dict:
    """Nodes + edges for the map view."""
    rows = db.q("SELECT id,title,kind,created_at,starred FROM notes WHERE user_id=? AND archived=0 "
                "ORDER BY created_at DESC LIMIT ?", (user_id, limit))
    ids = [r["id"] for r in rows]
    nodes = [{"id": r["id"], "title": r["title"], "kind": r["kind"],
              "ts": r["created_at"], "starred": r["starred"],
              "tags": db.note_tags(r["id"])[:3]} for r in rows]
    edges = []
    if ids:
        place = ",".join("?" * len(ids))
        for e in db.q(f"SELECT a_id,b_id,score FROM connections "
                      f"WHERE a_id IN ({place}) AND b_id IN ({place})", ids + ids):
            edges.append({"a": e["a_id"], "b": e["b_id"], "w": round(e["score"], 3)})
    return {"nodes": nodes, "edges": edges}


# ------------------------------------------------------------------ resurface


def resurface(user_id: int, n: int = 3) -> list[dict]:
    """Pick notes worth seeing again: old, unrevisited, and not recently resurfaced.

    Scores by a spaced-repetition-ish curve — value peaks around 30-400 days old,
    boosted for starred notes, damped every time we've already shown it.
    """
    rows = db.q("SELECT * FROM notes WHERE user_id=? AND archived=0", (user_id,))
    now = db.now()
    scored = []
    for r in rows:
        age = (now - r["created_at"]) / 86400
        if age < 7:
            continue
        if r["resurfaced_at"] and (now - r["resurfaced_at"]) < 45 * 86400:
            continue
        curve = math.exp(-((math.log(max(age, 1)) - math.log(90)) ** 2) / 1.6)
        score = curve * (1.6 if r["starred"] else 1.0) * (0.7 ** (r["resurface_count"] or 0))
        score *= 1.0 + 0.25 * min(len(r["body"] or ""), 2000) / 2000
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    picked = scored[:n]
    out = []
    for score, r in picked:
        db.ex("UPDATE notes SET resurfaced_at=?, resurface_count=resurface_count+1 WHERE id=?",
              (now, r["id"]))
        d = search._pack(r, score)
        d["age_days"] = int((now - r["created_at"]) / 86400)
        out.append(d)
    return out


def on_this_day(user_id: int) -> list[dict]:
    today = dt.date.today()
    rows = db.q("SELECT * FROM notes WHERE user_id=? AND archived=0", (user_id,))
    out = []
    for r in rows:
        d = dt.date.fromtimestamp(r["created_at"])
        if d.month == today.month and d.day == today.day and d.year != today.year:
            out.append(search._pack(r, 1.0))
    return out


# ------------------------------------------------------------------ digest


def weekly_digest(user_id: int, days: int = 7) -> Optional[dict]:
    since = db.now() - days * 86400
    rows = db.q("SELECT * FROM notes WHERE user_id=? AND created_at>=? ORDER BY created_at",
                (user_id, since))
    if len(rows) < 3:
        return None
    notes = [search._pack(r, 1.0) for r in rows]
    period = "this week" if days <= 8 else f"the last {days} days"
    text = llm.digest(notes, period) if llm.available() else \
        "\n".join(f"- {n['title']}" for n in notes)
    th = themes(user_id, top=6, days=days)
    if th:
        text += "\n\n**Themes:** " + ", ".join(
            f"{t['tag']} ({t['count']})"
            + (" 🔥" if t["state"] == "hot" and config.GUILT_MECHANICS else "")
            for t in th)
    cur = db.ex("INSERT INTO outputs(user_id,kind,title,content,note_ids,share_id,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (user_id, "digest", f"Digest — {dt.date.today():%b %d}", text,
                 json.dumps([n["id"] for n in notes]), None, db.now()))  # private until shared
    return {"id": cur.lastrowid, "content": text, "count": len(notes)}


# ------------------------------------------------------------------ stats


def stats(user_id: int) -> dict:
    total = db.q1("SELECT COUNT(*) c FROM notes WHERE user_id=?", (user_id,))["c"]
    week = db.q1("SELECT COUNT(*) c FROM notes WHERE user_id=? AND created_at>=?",
                 (user_id, db.now() - 7 * 86400))["c"]
    starred = db.q1("SELECT COUNT(*) c FROM notes WHERE user_id=? AND starred=1", (user_id,))["c"]
    tags = db.q1("SELECT COUNT(*) c FROM tags WHERE user_id=?", (user_id,))["c"]
    conns = db.q1("SELECT COUNT(*) c FROM connections", ())["c"]
    kinds = {r["kind"]: r["c"] for r in db.q(
        "SELECT kind, COUNT(*) c FROM notes WHERE user_id=? GROUP BY kind ORDER BY c DESC",
        (user_id,))}
    first = db.q1("SELECT MIN(created_at) m FROM notes WHERE user_id=?", (user_id,))["m"]

    # daily counts for the last 12 weeks (heatmap)
    days = collections.Counter()
    for r in db.q("SELECT created_at FROM notes WHERE user_id=? AND created_at>=?",
                  (user_id, db.now() - 84 * 86400)):
        days[dt.date.fromtimestamp(r["created_at"]).isoformat()] += 1

    streak = 0
    d = dt.date.today()
    while days.get(d.isoformat(), 0) > 0 or (streak == 0 and d == dt.date.today()):
        if days.get(d.isoformat(), 0) == 0:
            if d == dt.date.today():
                d -= dt.timedelta(days=1)
                continue
            break
        streak += 1
        d -= dt.timedelta(days=1)

    guilt = config.GUILT_MECHANICS
    return {"total": total, "week": week, "starred": starred, "tags": tags,
            "connections": conns, "kinds": kinds,
            "streak": streak if guilt else 0,
            "guilt_mechanics": guilt,
            "heatmap": dict(days),
            "since": dt.date.fromtimestamp(first).isoformat() if first else None,
            "embeddings": embeddings.model_name()}


# ------------------------------------------------------------------ export


def export_markdown(user_id: int) -> bytes:
    """Everything as an Obsidian-friendly zip."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        rows = db.q("SELECT * FROM notes WHERE user_id=? ORDER BY created_at", (user_id,))
        index = ["# Synapse export", "",
                 f"{len(rows)} notes · exported {dt.date.today():%Y-%m-%d}", ""]
        for r in rows:
            tags = db.note_tags(r["id"])
            date = dt.datetime.fromtimestamp(r["created_at"])
            slug = re.sub(r"[^a-z0-9]+", "-", (r["title"] or "note").lower()).strip("-")[:60]
            fname = f"notes/{date:%Y-%m-%d}-{r['id']}-{slug or 'note'}.md"
            conns = db.q("SELECT a_id,b_id FROM connections WHERE a_id=? OR b_id=?",
                         (r["id"], r["id"]))
            linked = [c["b_id"] if c["a_id"] == r["id"] else c["a_id"] for c in conns]
            fm = ["---", f"title: {json.dumps(r['title'] or '')}",
                  f"created: {date.isoformat()}", f"kind: {r['kind']}",
                  f"tags: [{', '.join(tags)}]"]
            if r["source_url"]:
                fm.append(f"source: {r['source_url']}")
            if r["starred"]:
                fm.append("starred: true")
            fm.append("---")
            body = "\n".join(fm) + "\n\n" + (r["body"] or "")
            if r["summary"]:
                body += f"\n\n> {r['summary']}"
            if linked:
                body += "\n\n## Related\n" + "\n".join(f"- [[note-{i}]]" for i in linked)
            z.writestr(fname, body)
            index.append(f"- [[{fname[6:-3]}|{r['title']}]] — {date:%Y-%m-%d}")
        z.writestr("INDEX.md", "\n".join(index))
        for o in db.q("SELECT * FROM outputs WHERE user_id=? ORDER BY created_at", (user_id,)):
            d = dt.datetime.fromtimestamp(o["created_at"])
            slug = re.sub(r"[^a-z0-9]+", "-", (o["title"] or o["kind"]).lower()).strip("-")[:60]
            z.writestr(f"writing/{d:%Y-%m-%d}-{slug}.md", o["content"])
    return buf.getvalue()
