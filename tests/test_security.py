"""Security + API-contract regressions found by verification on 2026-10-08.

1. Public share page /s/<id> ran script hidden in a note (unescaped title, raw HTML
   passed through markdown). Now: escaped titles, allowlist-sanitized bodies, CSP,
   and sharing is opt-in + revocable.
2. claude-sonnet-5 rejects temperature/top_p/top_k with a 400. Now: the central
   payload builder drops them for that model family; Haiku keeps them.

    python -m tests.test_security
"""
import os
import re
import sys
import tempfile
import traceback

TMP = tempfile.mkdtemp(prefix="synapse-sec-")
os.environ["SYNAPSE_DATA_DIR"] = TMP
os.environ["SYNAPSE_DB"] = os.path.join(TMP, "sec.db")
os.environ["ANTHROPIC_API_KEY"] = "sk-test-fake"   # never used: _post is replaced below
os.environ["SYNAPSE_SCHEDULER"] = "0"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["ALLOWED_TELEGRAM_IDS"] = "777,778"   # expand acts as 777; 778 is a second allowed account
os.environ["SYNAPSE_MODEL_SMART"] = "claude-sonnet-5"
os.environ["SYNAPSE_MODEL_FAST"] = "claude-haiku-4-5"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import brain, config, db, ingest, llm, sanitize, telegram  # noqa: E402

PASS, FAIL = [], []
CALLS = []
XSS = '<img src=x onerror="window.__synv_xss=1"> synverify escape check'


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def fake_post(payload, timeout=120.0):
    CALLS.append(payload)
    msgs = payload["messages"]
    if len(msgs) > 1 and msgs[-1]["role"] == "assistant":
        return {"content": [{"type": "text", "text": '"title":"t","tags":[],"kind":"note"}'}]}
    return {"content": [{"type": "text", "text": "# Out\n\nok"}]}


OLD_SW_CACHE = "synapse-v1"   # the name that cached /s/ pages before 2026-10-08

SW_SIM = r"""
const fs = require('fs'), vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
const ORIGIN = 'http://sw.test';
const stores = new Map();                       // cache name -> Map(url -> response)
const keyOf = r => (typeof r === 'string' ? new URL(r, ORIGIN).href : r.url);
const mkCache = name => { if (!stores.has(name)) stores.set(name, new Map()); const m = stores.get(name);
  return { addAll: async urls => urls.forEach(u => m.set(keyOf(u), resp(200, u))),
           put: async (req, r) => { m.set(keyOf(req), r); },
           match: async req => m.get(keyOf(req)) }; };
const caches = {
  open: async n => mkCache(n), keys: async () => [...stores.keys()],
  delete: async n => stores.delete(n),
  match: async req => { for (const m of stores.values()) if (m.has(keyOf(req))) return m.get(keyOf(req)); },
};
function resp(status, url) { return { ok: status >= 200 && status < 300, status, url,
  body: 'net:' + url, clone() { return this; } }; }
const NET = {};                                   // path -> status served by the "network"
const fetchMock = async req => { const u = new URL(keyOf(req)); return resp(NET[u.pathname] || 200, u.href); };
const handlers = {};
const self = { location: { origin: ORIGIN }, addEventListener: (t, f) => (handlers[t] = f),
  skipWaiting: async () => {}, clients: { claim: async () => {} } };
const ctx = { self, caches, fetch: fetchMock, URL, location: self.location, console, Promise };
vm.createContext(ctx); vm.runInContext(src, ctx);
async function run(type, e) { let p = null; e.waitUntil = x => (p = x); handlers[type](e); await p; }
async function fetchEv(path) {
  let responded = false, p = null;
  handlers.fetch({ request: { url: ORIGIN + path, method: 'GET' }, respondWith: x => { responded = true; p = x; } });
  const r = p ? await p : null; await new Promise(z => setTimeout(z, 5));
  return { responded, body: r && r.body };
}
(async () => {
  const out = {};
  // a browser that ran the old worker: synapse-v1 holds a share page and a login page
  const old = mkCache('synapse-v1'); await old.put(ORIGIN + '/s/abc', resp(200, '/s/abc'));
  await old.put(ORIGIN + '/auth/tok', resp(200, '/auth/tok'));
  await run('install', {}); await run('activate', {});
  out.cachesAfterActivate = [...stores.keys()];
  // even if a /s/ page were somehow in the current cache, it must not be served
  await (await caches.open([...stores.keys()][0])).put(ORIGIN + '/s/stale', resp(200, 'STALE'));
  out.paths = {};
  for (const p of ['/s/abc', '/s/stale', '/auth/tok', '/api/notes/3/share', '/api/outputs/9/share',
                   '/api/export', '/api/notes', '/icon.svg', '/static/x.js'])
    out.paths[p] = await fetchEv(p);
  NET['/api/notes/77'] = 404; await fetchEv('/api/notes/77');
  out.cachedUrls = [...stores.values()].flatMap(m => [...m.keys()]).map(u => new URL(u).pathname);
  console.log(JSON.stringify(out));
})().catch(e => { console.log(JSON.stringify({ error: String(e) })); });
"""


def sw_check(app):
    import json as _json
    import re as _re
    import shutil
    import subprocess
    r = app.test_client().get("/sw.js")
    js = r.get_data(as_text=True)
    check("GET /sw.js served as JS, no-cache", r.status_code == 200 and "javascript" in r.mimetype
          and "no-cache" in r.headers.get("Cache-Control", ""), r.headers.get("Cache-Control"))
    m = _re.search(r"const CACHE\s*=\s*'([^']+)'", js)
    name = m.group(1) if m else ""
    check("cache name bumped from the old value", bool(name) and name != OLD_SW_CACHE, name)
    check("sw.js has a /s/ bypass rule", "/^\\/s\\//" in js, js[:200])
    check("sw.js has an /auth/ bypass rule", "/^\\/auth\\//" in js)
    check("bypass runs before any respondWith", "if (neverCache(url)) return;" in js
          and js.index("if (neverCache(url)) return;") < js.index("e.respondWith"))
    check("activate deletes every cache != current",
          "keys.filter(k => k !== CACHE).map(k => caches.delete(k))" in js)
    tmp = os.path.join(TMP, "sw.js")
    open(tmp, "w").write(js)
    node = shutil.which("node")
    if not node:
        print("  skip  behavioural service-worker simulation (node not installed)")
        return
    p = subprocess.run([node, "-e", SW_SIM, tmp], capture_output=True, text=True, timeout=30)
    try:
        res = _json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        check("service-worker simulation ran", False, (p.stderr or p.stdout)[-300:])
        return
    check("service-worker simulation ran", "error" not in res, res.get("error"))
    if "error" in res:
        return
    check("activate removed synapse-v1 (old /s/ + /auth/ copies gone)",
          res["cachesAfterActivate"] == [name], str(res["cachesAfterActivate"]))
    paths = res["paths"]
    for pth in ("/s/abc", "/s/stale", "/auth/tok", "/api/notes/3/share", "/api/outputs/9/share", "/api/export"):
        check(f"SW passes {pth} straight to network (no respondWith)", paths[pth]["responded"] is False)
    for pth in ("/api/notes", "/icon.svg", "/static/x.js"):
        check(f"SW still handles {pth}", paths[pth]["responded"] is True)
    cached = res["cachedUrls"]
    check("no /s/ or /auth/ URL stored by the SW (besides the planted one)",
          not any(u.startswith(("/s/", "/auth/")) and u != "/s/stale" for u in cached), str(cached))
    check("share/export API responses not stored",
          not any(u.endswith("/share") or u == "/api/export" for u in cached), str(cached))
    check("failed API responses (404) not stored", "/api/notes/77" not in cached, str(cached))
    check("successful API responses still cached for offline", "/api/notes" in cached, str(cached))


def main():
    print("\n— sanitizer —")
    c = sanitize.markdown_to_safe_html
    out = c(XSS)
    check("img onerror removed", "onerror" not in out and "<img" not in out, out)
    check("text kept", "synverify escape check" in out, out)
    out = c("<script>window.x=1</script>hello<style>p{}</style>")
    check("script + content dropped", "<script" not in out and "window.x" not in out and "hello" in out, out)
    out = c('<iframe src="https://e.co"></iframe><object data=x></object><embed src=x>'
            '<svg onload=alert(1)><circle/></svg>after')
    check("iframe/object/embed/svg dropped", all(t not in out for t in
          ("<iframe", "<object", "<embed", "<svg", "onload")) and "after" in out, out)
    out = c('<div onclick="x()" onmouseover=y>hi</div><p style="color:red">p</p>')
    check("on* + style attributes dropped", "onclick" not in out and "onmouseover" not in out
          and "style" not in out and "hi" in out, out)
    for bad in ("javascript:alert(1)", "JaVaScRiPt:alert(1)", "jav&#x61;script:alert(1)",
                "java\tscript:alert(1)", " javascript:alert(1)", "data:text/html,<b>x</b>",
                "vbscript:x", "javascript&colon;alert(1)"):
        o = c(f'<a href="{bad}">x</a> [y]({bad.replace(" ", "")})')
        check(f"href blocked: {bad!r}", not re.search(r"<a [^>]*href", o), o)
    o = c('<img src="data:image/png;base64,AAAA"><img src="javascript:x"><img src="//evil/x.png">')
    check("img src only http(s)", "<img" not in o, o)
    o = c("</article><h1>x</h1>")
    check("cannot close the page's <article>", "</article>" not in o, o)
    o = c("<!-- <script>x</script> -->ok")
    check("comments dropped", "<!--" not in o and "ok" in o, o)

    md = ("# Head\n\nSome **bold** and _it_ and `code`.\n\n- one\n- [two](https://a.co/x?y=1&z=2)\n\n"
          "Para between.\n\n1. first\n\n> quoted\n\n```python\nif a < b:\n    pass\n```\n\n"
          "| a | b |\n|:--|--:|\n| 1 | 2 |\n\n![pic](https://img.example/p.png)\n\n[rel](/s/abc) [top](#top)")
    o = c(md)
    for frag, why in (("<h1>Head</h1>", "heading"), ("<strong>bold</strong>", "bold"),
                      ("<em>it</em>", "em"), ("<code>code</code>", "inline code"),
                      ("<li>one</li>", "list"), ('href="https://a.co/x?y=1&amp;z=2"', "https link"),
                      ("<ol>", "ordered list"), ("<blockquote>", "blockquote"),
                      ('<code class="language-python">if a &lt; b:', "fenced code + escaping"),
                      ('<th align="left">a</th>', "table + alignment"), ("<td", "table cell"),
                      ('src="https://img.example/p.png"', "https image"),
                      ('href="/s/abc"', "relative link"), ('href="#top"', "anchor link")):
        check(f"markdown kept: {why}", frag in o, o[:300])

    print("\n— share page (opt-in, escaped, revocable) —")
    from app.main import app
    db.init_db()
    uid = db.get_or_create_user("4242", "alex")["id"]
    other = db.get_or_create_user("5353", "someone")["id"]
    llm._post = fake_post
    n = ingest.capture(uid, text=XSS + "\n\n<script>window.__synv_xss=2</script>body text",
                       source="test", enrich=False)
    check("capture mints no share id", n["share_id"] is None)
    check("db row has no share id",
          db.q1("SELECT share_id FROM notes WHERE id=?", (n["id"],))["share_id"] is None)
    tok = db.new_id(16)
    db.ex("INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)",
          (tok, uid, db.now(), db.now() + 3600))
    tok2 = db.new_id(16)
    db.ex("INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)",
          (tok2, other, db.now(), db.now() + 3600))
    cl = app.test_client()
    cl.set_cookie("sy", tok, domain="localhost")
    anon = app.test_client()
    intruder = app.test_client()
    intruder.set_cookie("sy", tok2, domain="localhost")

    lt = db.new_id(16)
    db.ex("INSERT INTO sessions(token,user_id,created_at,expires_at) VALUES(?,?,?,?)",
          (lt, uid, db.now(), db.now() + 3600))
    r = app.test_client().get(f"/auth/{lt}")
    check("magic link page renders (You're in + cookie)", r.status_code == 200
          and b"You're in" in r.data and "sy=" in r.headers.get("Set-Cookie", ""), r.status_code)
    r = app.test_client().get("/auth/not-a-real-token")
    check("bad magic link says expired", r.status_code == 401 and b"Link expired" in r.data)
    r = app.test_client().get("/")
    check("logged-out / shows the private gate", r.status_code == 200 and b"This brain is private" in r.data)
    check("share needs login", anon.post(f"/api/notes/{n['id']}/share").status_code == 401)
    check("cannot share someone else's note",
          intruder.post(f"/api/notes/{n['id']}/share").status_code == 404)
    r = cl.get(f"/api/notes/{n['id']}/share")
    check("GET share reports private", r.status_code == 200 and r.json["shared"] is False)
    r = cl.post(f"/api/notes/{n['id']}/share")
    sid = r.json["share_id"]
    check("POST share mints a link", r.status_code == 200 and r.json["shared"] and sid)
    check("POST share is idempotent", cl.post(f"/api/notes/{n['id']}/share").json["share_id"] == sid)
    check("note detail exposes share_id to owner", cl.get(f"/api/notes/{n['id']}").json["share_id"] == sid)

    page = anon.get(f"/s/{sid}")
    body = page.get_data(as_text=True)
    check("share page 200 without login", page.status_code == 200)
    check("title escaped in <h1>", "<h1>&lt;img src=x onerror=" in body, body[-600:])
    check("title escaped in <title>", "<title>&lt;img" in body)
    check("no live <img onerror>", "<img src" not in body and 'onerror="' not in body.replace("&quot;", ""))
    check("no <script> anywhere on the share page", "<script" not in body.lower())
    o = c("I need to style the <button> element and the <form> tag. Still here.")
    check("harmless tags dropped but text kept", "Still here." in o and "<button" not in o, o)
    check("note body text kept", "body text" in body)
    csp = page.headers.get("Content-Security-Policy", "")
    check("CSP blocks scripts on share page", "default-src 'none'" in csp and "script-src" not in csp, csp)
    check("share page noindex", "noindex" in page.headers.get("X-Robots-Tag", ""))

    r = cl.delete(f"/api/notes/{n['id']}/share")
    check("DELETE share revokes", r.status_code == 200 and r.json["shared"] is False)
    check("revoked link 404s", anon.get(f"/s/{sid}").status_code == 404)
    fresh = cl.post(f"/api/notes/{n['id']}/share").json["share_id"]
    check("re-share mints a fresh id", fresh != sid and fresh.startswith("n"))
    check("unknown share id 404s", anon.get("/s/nope-not-real").status_code == 404)
    check("revoked id is remembered",
          db.q1("SELECT 1 FROM revoked_shares WHERE share_id=?", (sid,)) is not None)
    db.ex("UPDATE notes SET share_id=? WHERE id=?", (sid, n["id"]))
    check("putting a revoked id back on the note still 404s",
          anon.get(f"/s/{sid}").status_code == 404)
    db.ex("UPDATE notes SET share_id=? WHERE id=?", (fresh, n["id"]))

    print("\n— outputs share —")
    for i in range(3):
        ingest.capture(uid, text=f"pricing thought number {i} #pricing", source="test", enrich=False)
    w = brain.write(uid, "summary", "#pricing")
    oid = w["id"]
    check("write output private by default",
          db.q1("SELECT share_id FROM outputs WHERE id=?", (oid,))["share_id"] is None)
    db.ex("UPDATE outputs SET title=?, content=? WHERE id=?",
          ('<script>x()</script>T', "# Hi\n\n<img src=x onerror=alert(1)>ok", oid))
    check("cannot share someone else's output",
          intruder.post(f"/api/outputs/{oid}/share").status_code == 404)
    osid = cl.post(f"/api/outputs/{oid}/share").json["share_id"]
    ob = anon.get(f"/s/{osid}").get_data(as_text=True)
    check("output share page sanitized", "onerror" not in ob and "<h1>Hi</h1>" in ob and "ok" in ob, ob[-300:])
    check("output title escaped", "<title>&lt;script&gt;x()&lt;/script&gt;T</title>" in ob)
    check("output links are prefixed", osid.startswith("o"))
    cl.delete(f"/api/outputs/{oid}/share")
    check("output link revoked", anon.get(f"/s/{osid}").status_code == 404)
    db.ex("UPDATE notes SET share_id=? WHERE id=?", ("same-sample", n["id"]))
    db.ex("UPDATE outputs SET share_id=? WHERE id=?", ("same-sample", oid))
    check("one id on a note and a draft serves neither",
          anon.get("/s/same-sample").status_code == 404)
    db.release_share("same-sample")
    check("releasing that id clears it from both tables",
          db.q1("SELECT share_id FROM notes WHERE id=?", (n["id"],))["share_id"] is None
          and db.q1("SELECT share_id FROM outputs WHERE id=?", (oid,))["share_id"] is None)
    r = cl.get("/api/outputs")
    check("outputs list still works", r.status_code == 200 and r.json["outputs"][0]["share_id"] is None)
    check("export still works", cl.get("/api/export").data[:2] == b"PK")

    print("\n— revoke_all_shares script —")
    from scripts import revoke_all_shares as rv
    cl.post(f"/api/notes/{n['id']}/share")
    check("dry run changes nothing", rv.main([]) == 0
          and db.q1("SELECT COUNT(*) c FROM notes WHERE share_id IS NOT NULL", ())["c"] == 1)
    check("--yes clears every link", rv.main(["--yes"]) == 0
          and db.q1("SELECT COUNT(*) c FROM notes WHERE share_id IS NOT NULL", ())["c"] == 0)

    print("\n— sampling params (claude-sonnet-5 rejects them) —")
    check("sonnet-5 refuses sampling", not llm.accepts_sampling("claude-sonnet-5"))
    check("dated sonnet-5 refuses sampling", not llm.accepts_sampling("claude-sonnet-5-20260115"))
    check("haiku accepts sampling", llm.accepts_sampling("claude-haiku-4-5"))
    p = llm.build_payload("claude-sonnet-5", [], 10, temperature=0.7, top_p=0.9, top_k=5)
    check("builder drops temperature/top_p/top_k for sonnet-5",
          not any(k in p for k in ("temperature", "top_p", "top_k")), str(p))
    p = llm.build_payload("claude-haiku-4-5", [], 10, "sys", temperature=0)
    check("builder keeps temperature=0 for haiku", p.get("temperature") == 0 and p["system"] == "sys")
    check("_post guard strips a hand-built payload",
          "temperature" not in llm._strip_unsupported({"model": "claude-sonnet-5", "temperature": 1}))

    CALLS.clear()
    llm.complete("ping")
    llm.answer("q?", [{"title": "t", "body": "b"}])
    llm.write_output("post", [{"title": "t", "body": "b"}])
    llm.digest([{"title": "t", "body": "b"}])
    llm.describe_image("AAAA", "image/png")
    llm.connection_reason({"title": "a"}, {"title": "b"})
    llm.enrich("hello world")
    llm.route_query("what did I say?")
    smart = [c for c in CALLS if c["model"] == "claude-sonnet-5"]
    fast = [c for c in CALLS if c["model"] == "claude-haiku-4-5"]
    check("5 smart call sites exercised (complete/ask/write/digest/vision)", len(smart) == 5, str(len(smart)))
    check("no sampling key on any smart call",
          not any(k in c for c in smart for k in ("temperature", "top_p", "top_k")))
    check("fast calls keep temperature", len(fast) == 3 and all("temperature" in c for c in fast))

    # Telegram 'expand' button (exp:<id> callback) goes through llm.complete on the smart model.
    sent = []
    telegram.call = lambda method, **kw: (sent.append((method, kw)) or {"ok": True, "result": {}})
    tg_uid = db.get_or_create_user("777", "alex")["id"]
    tn = ingest.capture(tg_uid, text="expand me please", source="test", enrich=False)
    CALLS.clear()
    try:
        telegram.handle_update({"callback_query": {
            "id": "1", "data": f"exp:{tn['id']}", "from": {"id": 777, "first_name": "k"},
            "message": {"message_id": 5, "chat": {"id": 777}}}})
    except Exception as e:  # noqa: BLE001
        print("    (expand handler raised:", e, ")")
    exp = [c for c in CALLS if c["model"] == "claude-sonnet-5"]
    check("telegram expand reached the smart model", len(exp) == 1, str(len(CALLS)))
    check("telegram expand sends no temperature",
          exp and not any(k in exp[0] for k in ("temperature", "top_p", "top_k")))

    print("\n— telegram callbacks stay on the caller's notes —")
    sent = []
    telegram.call = lambda method, **kw: (sent.append((method, kw)) or {"ok": True, "result": {}})
    other = db.get_or_create_user("778", "other")["id"]
    check("second allowed account is a different user", other != uid)
    owned = ingest.capture(other, text="the other account's own sample note", source="test", enrich=False)
    starred = db.q1("SELECT starred FROM notes WHERE id=?", (n["id"],))["starred"]
    def cb_as(data, who):
        telegram.handle_update({"callback_query": {
            "id": "x", "data": data, "from": {"id": int(who)},
            "message": {"message_id": 3, "chat": {"id": int(who)}}}})
    cb_as(f"star:{n['id']}", "778")
    check("other user cannot star this note",
          db.q1("SELECT starred FROM notes WHERE id=?", (n["id"],))["starred"] == starred)
    cb_as(f"del:{n['id']}", "778")
    check("other user cannot delete this note",
          db.q1("SELECT COUNT(*) c FROM notes WHERE id=?", (n["id"],))["c"] == 1)
    before_calls = len(CALLS)
    cb_as(f"exp:{n['id']}", "778")
    check("other user expand does not send the note to the model", len(CALLS) == before_calls)
    cb_as(f"del:{owned['id']}", "778")
    check("the other user can still delete their own note",
          db.q1("SELECT COUNT(*) c FROM notes WHERE id=?", (owned["id"],))["c"] == 0)

    print("\n— setup needs the server secret —")
    hooked = []
    telegram.set_webhook = lambda base: hooked.append(base) or {"ok": True}
    telegram.set_commands = lambda: {"ok": True}
    telegram.call = lambda method, **kw: {"ok": True, "result": {}}
    old_token = config.TELEGRAM_TOKEN
    config.TELEGRAM_TOKEN = "123:FAKE"
    try:
        r = app.test_client().get("/setup?base=https://evil.example")
        check("setup without the secret is hidden", r.status_code == 404 and hooked == [])
        r = app.test_client().get("/setup?key=nope&base=https://evil.example")
        check("setup with the wrong secret is hidden", r.status_code == 404 and hooked == [])
        r = app.test_client().get("/setup?key=" + config.SECRET_KEY)
        check("setup with the secret registers this host",
              r.status_code == 200 and hooked == [config.BASE_URL], str(hooked))
    finally:
        config.TELEGRAM_TOKEN = old_token

    print("\n— service worker never caches share pages / login links —")
    sw_check(app)

    print(f"\n{'='*54}\n  {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("  failing: " + ", ".join(FAIL))
    print("=" * 54)
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
