"""End-to-end smoke tests. No network, no API keys required.

    python -m tests.test_smoke
"""
import json
import os
import sys
import tempfile
import traceback

TMP = tempfile.mkdtemp(prefix="synapse-test-")
os.environ["SYNAPSE_DATA_DIR"] = TMP
os.environ["SYNAPSE_DB"] = os.path.join(TMP, "test.db")
os.environ.pop("ANTHROPIC_API_KEY", None)      # force heuristic path
os.environ["SYNAPSE_SCHEDULER"] = "0"
os.environ["TELEGRAM_BOT_TOKEN"] = ""

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import brain, db, embeddings, ingest, llm, search, telegram  # noqa: E402
from app.main import app  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def main():
    db.init_db()
    u = db.get_or_create_user("12345", "alex")
    uid = u["id"]
    print("\n— capture —")

    n1 = ingest.capture(uid, text="Pricing thought: three tiers beats two because the middle "
                                  "tier is a decoy. #pricing", source="test")
    check("text capture returns a note", isinstance(n1, dict) and n1["id"] > 0)
    check("auto title generated", bool(n1["title"]))
    check("tags extracted", len(n1["tags"]) > 0, str(n1["tags"]))
    check("embedding stored",
          db.q1("SELECT embedding FROM notes WHERE id=?", (n1["id"],))["embedding"] is not None)
    check("private by default (no share id at capture)", n1["share_id"] is None)

    n2 = ingest.capture(uid, text="More pricing: nobody buys storage, they buy never losing "
                                  "the thing. Price against the fear.", source="test")
    n3 = ingest.capture(uid, text="Went for a long run this morning, knees felt great, "
                                  "should do the trail loop next week.", source="test")
    check("three notes stored",
          db.q1("SELECT COUNT(*) c FROM notes WHERE user_id=?", (uid,))["c"] == 3)

    print("\n— pdf + image + doc paths —")
    pdf_bytes = _tiny_pdf()
    n4 = ingest.capture(uid, file_bytes=pdf_bytes, file_name="memo.pdf",
                        mime="application/pdf", source="test")
    check("pdf ingested as doc", n4["kind"] == "doc")
    check("pdf text extracted or explained", len(n4["body"]) > 10, n4["body"][:60])
    check("file row written",
          db.q1("SELECT COUNT(*) c FROM files WHERE note_id=?", (n4["id"],))["c"] == 1)

    n5 = ingest.capture(uid, file_bytes=b"line one\nline two about pricing",
                        file_name="notes.txt", mime="text/plain", source="test")
    check("text file ingested", "line two" in n5["body"])

    print("\n— search —")
    kw = search.keyword(uid, "pricing tiers")
    check("fts5 keyword search returns hits", len(kw) >= 1, str(kw))
    vec = search.vector(uid, "how should I price this")
    check("vector search returns scored ids", len(vec) >= 1)
    hits = search.hybrid(uid, "pricing", limit=5)
    check("hybrid search finds pricing notes", len(hits) >= 2, str([h["title"] for h in hits]))
    top_ids = {h["id"] for h in hits[:2]}
    check("pricing notes rank above the running note", n3["id"] not in top_ids)
    check("hybrid handles empty query", len(search.hybrid(uid, "")) >= 1)
    check("hybrid survives punctuation", isinstance(search.hybrid(uid, 'what??? "x" (y)'), list))

    print("\n— connections —")
    conns = ingest.autolink(n2["id"], uid)
    check("autolink runs", isinstance(conns, list))
    sim = search.similar_to(n1["id"], uid, limit=3)
    check("similar_to returns neighbours", len(sim) >= 1)

    print("\n— ask (offline fallback) —")
    res = brain.ask(uid, "what did I think about pricing?")
    check("ask returns answer + citations", bool(res["answer"]) and len(res["citations"]) >= 1)
    check("chat history persisted",
          db.q1("SELECT COUNT(*) c FROM chats WHERE user_id=?", (uid,))["c"] == 2)

    print("\n— selectors —")
    check("gather by tag", len(brain.gather(uid, "#pricing")) >= 1)
    check("gather by last N", len(brain.gather(uid, "last 3")) == 3)
    check("gather by ids", len(brain.gather(uid, f"ids:{n1['id']},{n2['id']}")) == 2)
    check("gather by free text", len(brain.gather(uid, "pricing")) >= 1)

    print("\n— reminders / time parsing —")
    for phrase in ("tomorrow at 9am", "in 2 hours", "next friday", "tonight", "in 3 days"):
        check(f"parse_when('{phrase}')", ingest.parse_when(phrase) is not None)
    check("parse_when rejects nonsense", ingest.parse_when("") is None)

    print("\n— themes / stats / resurface —")
    th = brain.themes(uid)
    check("themes computed", isinstance(th, list) and len(th) >= 1)
    st = brain.stats(uid)
    check("stats has totals", st["total"] == 5, str(st["total"]))
    check("stats heatmap present", isinstance(st["heatmap"], dict))
    check("resurface returns list", isinstance(brain.resurface(uid), list))
    check("constellation shape", set(brain.constellation(uid)) == {"nodes", "edges"})

    print("\n— export —")
    z = brain.export_markdown(uid)
    check("export produces a zip", z[:2] == b"PK" and len(z) > 400, str(len(z)))

    print("\n— telegram formatting —")
    h = telegram.md_to_html("**bold** and _it_ and `code` and [x](https://a.co) & <script>")
    check("md->html bold", "<b>bold</b>" in h)
    check("md->html escapes html", "&lt;script&gt;" in h, h)
    check("md->html link", 'href="https://a.co"' in h)
    check("long messages chunk", len(telegram._chunk("x" * 9000)) >= 2)
    card = telegram._saved_card(n1)
    check("saved card renders", n1["title"] in card)

    print("\n— http api —")
    tok = db.new_id(16)
    db.ex("INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)",
          (tok, uid, db.now(), db.now() + 3600))
    c = app.test_client()
    c.set_cookie("sy", tok, domain="localhost")

    check("unauth blocked", app.test_client().get("/api/notes").status_code == 401)
    r = c.get("/api/me")
    check("GET /api/me", r.status_code == 200 and r.json["stats"]["total"] == 5)
    r = c.get("/api/notes")
    check("GET /api/notes", r.status_code == 200 and len(r.json["notes"]) == 5)
    r = c.get("/api/notes?q=pricing")
    check("GET /api/notes?q=", r.status_code == 200 and len(r.json["notes"]) >= 2)
    r = c.post("/api/notes", json={"text": "A brand new thought from the web app about design."})
    check("POST /api/notes", r.status_code == 200 and r.json["id"] > 0)
    new_id = r.json["id"]
    r = c.patch(f"/api/notes/{new_id}", json={"starred": 1, "title": "Renamed"})
    check("PATCH /api/notes", r.status_code == 200 and r.json["title"] == "Renamed")
    r = c.get(f"/api/notes/{new_id}")
    check("GET note detail w/ related", r.status_code == 200 and "related" in r.json)
    r = c.post("/api/ask", json={"q": "pricing"})
    check("POST /api/ask", r.status_code == 200 and "answer" in r.json)
    r = c.get("/api/themes")
    check("GET /api/themes", r.status_code == 200)
    r = c.get("/api/constellation")
    check("GET /api/constellation", r.status_code == 200)
    r = c.get("/api/tags")
    check("GET /api/tags", r.status_code == 200 and len(r.json["tags"]) >= 1)
    r = c.get("/api/resurface")
    check("GET /api/resurface", r.status_code == 200)
    r = c.get("/api/reminders")
    check("GET /api/reminders", r.status_code == 200)
    r = c.get("/api/export")
    check("GET /api/export", r.status_code == 200 and r.data[:2] == b"PK")
    r = c.get("/healthz")
    check("GET /healthz", r.status_code == 200 and r.json["ok"])
    r = c.get("/manifest.webmanifest")
    check("GET manifest", r.status_code == 200 and r.json["name"])
    r = c.get("/icon.svg")
    check("GET icon", r.status_code == 200 and b"<svg" in r.data)
    r = c.get("/")
    check("GET / serves app", r.status_code == 200 and b"Synapse" in r.data)
    r = c.get("/sw.js")
    check("GET /sw.js", r.status_code == 200)
    r = c.post(f"/api/notes/{n1['id']}/share")
    share = r.json.get("share_id") if r.status_code == 200 else None
    check("POST share creates a link", bool(share) and r.json["url"].endswith(f"/s/{share}"))
    r = app.test_client().get(f"/s/{share}")
    check("public share page", r.status_code == 200 and b"<article" in r.data)
    r = c.delete(f"/api/notes/{n1['id']}/share")
    check("DELETE share revokes the link", r.status_code == 200 and r.json["shared"] is False
          and app.test_client().get(f"/s/{share}").status_code == 404)
    r = c.delete(f"/api/notes/{new_id}")
    check("DELETE note", r.status_code == 200
          and db.q1("SELECT COUNT(*) c FROM notes WHERE user_id=?", (uid,))["c"] == 5)
    r = c.get("/tg/wrong-secret")
    check("webhook rejects bad secret", r.status_code in (404, 405))

    print("\n— fts integrity after edit/delete —")
    check("fts row count matches notes",
          db.q1("SELECT COUNT(*) c FROM fts_map", ())["c"]
          == db.q1("SELECT COUNT(*) c FROM notes", ())["c"])
    check("search still finds edited note", len(search.hybrid(uid, "pricing")) >= 2)

    print(f"\n{'='*54}\n  {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("  failing: " + ", ".join(FAIL))
    print("=" * 54)
    return 1 if FAIL else 0


def _tiny_pdf() -> bytes:
    """A minimal valid PDF with real extractable text."""
    content = b"BT /F1 14 Tf 72 720 Td (Budget memo: the Auburn project needs 40k more.) Tj ET"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs)+1}\n".encode() + b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF").encode()
    return bytes(out)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
