"""SQLite data layer: schema, migrations, and small helpers.

One file, no ORM, no server. Backing up your entire brain is `cp synapse.db`.
"""
from __future__ import annotations

import json
import math
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Iterable, Optional

import numpy as np

from . import config

_local = threading.local()


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id   TEXT UNIQUE,
    name          TEXT,
    tz            TEXT DEFAULT 'America/Chicago',
    created_at    REAL NOT NULL,
    last_seen_at  REAL,
    settings      TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS notes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind          TEXT NOT NULL DEFAULT 'note',   -- note|link|voice|image|doc|task
    title         TEXT,
    body          TEXT NOT NULL DEFAULT '',
    summary       TEXT,
    source_url    TEXT,
    source        TEXT DEFAULT 'telegram',        -- telegram|web|api|import
    meta          TEXT DEFAULT '{}',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    starred       INTEGER NOT NULL DEFAULT 0,
    archived      INTEGER NOT NULL DEFAULT 0,
    pinned        INTEGER NOT NULL DEFAULT 0,
    mood          TEXT,
    share_id      TEXT UNIQUE,
    embedding     BLOB,
    embed_model   TEXT,
    resurfaced_at REAL,
    resurface_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notes_user_created ON notes(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notes_kind ON notes(user_id, kind);

CREATE TABLE IF NOT EXISTS tags (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name      TEXT NOT NULL,
    kind      TEXT NOT NULL DEFAULT 'topic',   -- topic|person|project|place|entity
    color     TEXT,
    UNIQUE(user_id, name)
);

CREATE TABLE IF NOT EXISTS note_tags (
    note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    tag_id  INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (note_id, tag_id)
);
CREATE INDEX IF NOT EXISTS idx_note_tags_tag ON note_tags(tag_id);

CREATE TABLE IF NOT EXISTS connections (
    a_id   INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    b_id   INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    score  REAL NOT NULL,
    reason TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (a_id, b_id)
);

CREATE TABLE IF NOT EXISTS reminders (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    note_id   INTEGER REFERENCES notes(id) ON DELETE SET NULL,
    text      TEXT NOT NULL,
    due_at    REAL NOT NULL,
    sent_at   REAL,
    done      INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(due_at) WHERE sent_at IS NULL;

CREATE TABLE IF NOT EXISTS files (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id   INTEGER REFERENCES notes(id) ON DELETE CASCADE,
    path      TEXT NOT NULL,
    mime      TEXT,
    bytes     INTEGER,
    orig_name TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    thread     TEXT NOT NULL DEFAULT 'default',
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    citations  TEXT DEFAULT '[]',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chats_thread ON chats(user_id, thread, id);

CREATE TABLE IF NOT EXISTS outputs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,     -- post|brief|deck|thread|digest|essay
    title      TEXT,
    content    TEXT NOT NULL,
    prompt     TEXT,
    note_ids   TEXT DEFAULT '[]',
    share_id   TEXT UNIQUE,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    label      TEXT
);

CREATE TABLE IF NOT EXISTS revoked_shares (
    share_id   TEXT PRIMARY KEY,
    revoked_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);

CREATE TABLE IF NOT EXISTS tg_updates (
    update_id INTEGER PRIMARY KEY,
    seen_at   REAL NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
    title, body, tags,
    content='',
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS fts_map (
    rowid   INTEGER PRIMARY KEY,
    note_id INTEGER NOT NULL UNIQUE
);
"""


def connect() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(config.DB_PATH), timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        _local.conn = conn
    return conn


def init_db() -> None:
    conn = connect()
    conn.executescript(SCHEMA)
    conn.commit()


def q(sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
    return connect().execute(sql, tuple(args)).fetchall()


def q1(sql: str, args: Iterable = ()) -> Optional[sqlite3.Row]:
    return connect().execute(sql, tuple(args)).fetchone()


def ex(sql: str, args: Iterable = ()) -> sqlite3.Cursor:
    conn = connect()
    cur = conn.execute(sql, tuple(args))
    conn.commit()
    return cur


def now() -> float:
    return time.time()


def new_id(n: int = 12) -> str:
    return secrets.token_urlsafe(n)


# ---------------------------------------------------------------- kv


def kv_get(key: str, default=None):
    row = q1("SELECT v FROM kv WHERE k=?", (key,))
    if not row:
        return default
    try:
        return json.loads(row["v"])
    except Exception:
        return row["v"]


def kv_set(key: str, value) -> None:
    ex("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
       (key, json.dumps(value)))


def kv_claim(key: str, value) -> bool:
    """Set key to value in one statement. True only for the caller that changed it."""
    cur = ex("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v "
             "WHERE kv.v IS NOT excluded.v", (key, json.dumps(value)))
    return cur.rowcount == 1


def claim_update(update_id) -> bool:
    """True the first time a Telegram update_id is seen. Telegram re-delivers on timeouts."""
    if update_id is None:
        return True
    t = now()
    ex("DELETE FROM tg_updates WHERE seen_at<?", (t - 7 * 86400,))
    return ex("INSERT OR IGNORE INTO tg_updates(update_id, seen_at) VALUES(?,?)",
              (int(update_id), t)).rowcount == 1


# ---------------------------------------------------------------- users


def get_or_create_user(telegram_id: str | int | None, name: str = "") -> sqlite3.Row:
    tid = str(telegram_id) if telegram_id is not None else None
    if tid:
        row = q1("SELECT * FROM users WHERE telegram_id=?", (tid,))
        if row:
            ex("UPDATE users SET last_seen_at=? WHERE id=?", (now(), row["id"]))
            return row
    ex("INSERT INTO users(telegram_id, name, tz, created_at, last_seen_at) VALUES(?,?,?,?,?)",
       (tid, name or "you", config.TIMEZONE, now(), now()))
    return q1("SELECT * FROM users WHERE id=last_insert_rowid()")


def primary_user() -> Optional[sqlite3.Row]:
    return q1("SELECT * FROM users ORDER BY id LIMIT 1")


# ---------------------------------------------------------------- embeddings io


def vec_to_blob(v) -> bytes:
    a = np.asarray(v, dtype=np.float32)
    n = np.linalg.norm(a)
    if n > 0:
        a = a / n
    return a.tobytes()


def blob_to_vec(b: bytes | None):
    if not b:
        return None
    return np.frombuffer(b, dtype=np.float32)


# ---------------------------------------------------------------- tags


def tag_id(user_id: int, name: str, kind: str = "topic") -> int:
    name = name.strip().lstrip("#").lower()
    if not name:
        return 0
    row = q1("SELECT id FROM tags WHERE user_id=? AND name=?", (user_id, name))
    if row:
        return row["id"]
    cur = ex("INSERT INTO tags(user_id,name,kind) VALUES(?,?,?)", (user_id, name, kind))
    return cur.lastrowid


def set_note_tags(note_id: int, user_id: int, tags: list[dict | str]) -> list[str]:
    ex("DELETE FROM note_tags WHERE note_id=?", (note_id,))
    names = []
    for t in tags or []:
        if isinstance(t, str):
            nm, kd = t, "topic"
        else:
            nm, kd = t.get("name", ""), t.get("kind", "topic")
        tid = tag_id(user_id, nm, kd)
        if tid:
            ex("INSERT OR IGNORE INTO note_tags(note_id,tag_id) VALUES(?,?)", (note_id, tid))
            names.append(nm.strip().lstrip("#").lower())
    return names


def note_tags(note_id: int) -> list[str]:
    return [r["name"] for r in q(
        "SELECT t.name FROM tags t JOIN note_tags nt ON nt.tag_id=t.id WHERE nt.note_id=? ORDER BY t.name",
        (note_id,))]


# ---------------------------------------------------------------- fts


def fts_index(note_id: int, title: str, body: str, tags: str) -> None:
    row = q1("SELECT rowid FROM fts_map WHERE note_id=?", (note_id,))
    if row:
        rid = row["rowid"]
        ex("INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) VALUES('delete',?,?,?,?)",
           (rid, "", "", ""))
    else:
        cur = ex("INSERT INTO fts_map(note_id) VALUES(?)", (note_id,))
        rid = cur.lastrowid
    ex("INSERT INTO notes_fts(rowid, title, body, tags) VALUES(?,?,?,?)",
       (rid, title or "", body or "", tags or ""))


def fts_delete(note_id: int) -> None:
    row = q1("SELECT rowid FROM fts_map WHERE note_id=?", (note_id,))
    if not row:
        return
    ex("INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) VALUES('delete',?,?,?,?)",
       (row["rowid"], "", "", ""))
    ex("DELETE FROM fts_map WHERE note_id=?", (note_id,))


def release_share(share_id: str | None) -> None:
    """Retire a public id. The same string must never open a document again."""
    if not share_id:
        return
    ex("INSERT OR IGNORE INTO revoked_shares(share_id, revoked_at) VALUES(?,?)",
       (share_id, now()))
    ex("UPDATE notes SET share_id=NULL WHERE share_id=?", (share_id,))
    ex("UPDATE outputs SET share_id=NULL WHERE share_id=?", (share_id,))


def share_id_taken(share_id: str) -> bool:
    if q1("SELECT 1 FROM revoked_shares WHERE share_id=?", (share_id,)):
        return True
    for table in ("notes", "outputs"):
        if q1(f"SELECT 1 FROM {table} WHERE share_id=?", (share_id,)):
            return True
    return False


def delete_note(user_id: int, note_id: int) -> bool:
    """Delete one note the user owns. Returns False when it is not theirs."""
    row = q1("SELECT share_id FROM notes WHERE id=? AND user_id=?", (note_id, user_id))
    if not row:
        return False
    release_share(row["share_id"])
    fts_delete(note_id)
    ex("DELETE FROM notes WHERE id=? AND user_id=?", (note_id, user_id))
    return True


def toggle_star(user_id: int, note_id: int) -> Optional[int]:
    """Flip starred for a note this user owns. None if the note is not theirs."""
    row = q1("SELECT starred FROM notes WHERE id=? AND user_id=?", (note_id, user_id))
    if not row:
        return None
    new = 0 if row["starred"] else 1
    ex("UPDATE notes SET starred=? WHERE id=? AND user_id=?", (new, note_id, user_id))
    return new


def star_note(user_id: int, note_id: int) -> bool:
    """Star a note this user owns. False if the note is not theirs."""
    cur = ex("UPDATE notes SET starred=1 WHERE id=? AND user_id=?", (note_id, user_id))
    return cur.rowcount > 0


def note_dict(row: sqlite3.Row, with_tags: bool = True) -> dict:
    d = dict(row)
    d.pop("embedding", None)
    try:
        d["meta"] = json.loads(d.get("meta") or "{}")
    except Exception:
        d["meta"] = {}
    if with_tags:
        d["tags"] = note_tags(row["id"])
    return d
