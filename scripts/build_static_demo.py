#!/usr/bin/env python3
"""Build a static, read-only demo of the Synapse web app from the seeded sample brain.

It seeds a throwaway database with the made-up notes from scripts/seed_demo.py, records
what the API returns, and writes demo-site/ with the real UI plus a small fetch shim that
replays those answers. No server, no login, nothing real in it.

    python -m scripts.build_static_demo
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "demo-site"
data_dir = tempfile.mkdtemp(prefix="synapse-demo-")
os.environ.update(SYNAPSE_DATA_DIR=data_dir, SYNAPSE_SECRET="demo-build-only", SYNAPSE_SCHEDULER="0",
                  TELEGRAM_BOT_TOKEN="", ANTHROPIC_API_KEY="")
sys.path.insert(0, str(ROOT))

seed = subprocess.run([sys.executable, "-m", "scripts.seed_demo"], cwd=ROOT, env=os.environ,
                      capture_output=True, text=True, check=True).stdout
token = re.search(r"/auth/(\S+)", seed).group(1)

from app.main import app  # noqa: E402

c = app.test_client()
assert c.get(f"/auth/{token}").status_code in (200, 302)


def get(path):
    r = c.get(path)
    assert r.status_code == 200, (path, r.status_code)
    return r.get_json()


rec = {"me": get("/api/me"), "notes": get("/api/notes?limit=200")["notes"], "themes": get("/api/themes"),
       "outputs": get("/api/outputs"), "reminders": get("/api/reminders"), "resurface": get("/api/resurface"),
       "tags": get("/api/tags"), "chat": {"messages": []}, "note": {}}
for n in rec["notes"]:
    rec["note"][str(n["id"])] = get(f"/api/notes/{n['id']}")
rec["me"]["llm"] = True  # the demo replays one recorded answer, so skip the "no API key" notice
q = "What did I think about pricing?"
ask = c.post("/api/ask", json={"q": q}).get_json()
for k in ("answer", "text", "content"):
    if isinstance(ask.get(k), str):
        ask[k] = re.sub(r"^\(No ANTHROPIC_API_KEY[^)]*\)\s*", "Sample answer: these are the matching notes. With an Anthropic key, Synapse writes one short answer from them, with the same citations.\n\n", ask[k])
rec["ask"] = ask

SHIM = r"""
<script>
/* Static demo: replays recorded answers from made-up sample notes. Nothing is saved. */
(function(){
  var R = __DATA__;
  var json = function(o, s){ return new Response(JSON.stringify(o), {status: s || 200, headers: {'content-type': 'application/json'}}); };
  window.fetch = function(url, opts){
    opts = opts || {};
    var m = (opts.method || 'GET').toUpperCase();
    var u = new URL(url, location.href), p = u.pathname, a = u.searchParams;
    if (m !== 'GET') {
      if (p === '/api/ask') return Promise.resolve(json(R.ask));
      return Promise.resolve(json({error: 'This is a read-only demo. Run Synapse yourself to save things.'}, 403));
    }
    if (p === '/api/me') return Promise.resolve(json(R.me));
    if (p === '/api/notes') {
      var ns = R.notes.slice(), q = (a.get('q') || '').toLowerCase().trim(), tag = (a.get('tag') || '').toLowerCase().replace(/^#/, '');
      if (q) { var w = q.split(/\s+/); ns = ns.filter(function(n){ var t = ((n.title||'') + ' ' + (n.body||'') + ' ' + (n.tags||[]).join(' ')).toLowerCase(); return w.some(function(x){ return t.indexOf(x) >= 0; }); }); }
      if (tag) ns = ns.filter(function(n){ return (n.tags||[]).indexOf(tag) >= 0; });
      if (a.get('kind')) ns = ns.filter(function(n){ return n.kind === a.get('kind'); });
      if (a.get('starred') === '1') ns = ns.filter(function(n){ return n.starred; });
      var off = parseInt(a.get('offset') || '0', 10), lim = parseInt(a.get('limit') || '40', 10);
      return Promise.resolve(json({notes: ns.slice(off, off + lim)}));
    }
    var nm = p.match(/^\/api\/notes\/(\d+)$/);
    if (nm && R.note[nm[1]]) return Promise.resolve(json(R.note[nm[1]]));
    var map = {'/api/themes': R.themes, '/api/outputs': R.outputs, '/api/reminders': R.reminders,
               '/api/resurface': R.resurface, '/api/tags': R.tags, '/api/chat': R.chat};
    if (map[p]) return Promise.resolve(json(map[p]));
    return Promise.resolve(json({error: 'not in the demo'}, 404));
  };
  if (navigator.serviceWorker && navigator.serviceWorker.getRegistrations)
    navigator.serviceWorker.getRegistrations().then(function(rs){ rs.forEach(function(r){ r.unregister(); }); });
})();
</script>
"""
BANNER = ('<div style="background:#2a2147;color:#e9e4ff;font:500 12px/1.4 system-ui,sans-serif;text-align:center;padding:6px 10px">'
          'Work in progress · sample notes, nothing is saved · built nights and weekends with a team of AI agents · '
          '<a style="color:#c9bcff" href="https://github.com/tatekev/synapse-second-brain">source on GitHub</a></div>')

html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
shim = SHIM.replace("__DATA__", json.dumps(rec, ensure_ascii=False).replace("</", "<\\/"))
html = html.replace("<body>", "<body>" + BANNER, 1)
html = html.replace("<script>", shim + "<script>", 1)
html = html.replace("if('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(()=>{});", "")
# the service worker and manifest need a server; the demo skips them
html = re.sub(r"<link[^>]+rel=\"manifest\"[^>]*>", "", html)
if OUT.exists():
    shutil.rmtree(OUT)
OUT.mkdir()
(OUT / "index.html").write_text(html, encoding="utf-8")
icon = c.get("/icon.svg").get_data()
(OUT / "icon.svg").write_bytes(icon)
print("wrote", OUT / "index.html", len(html), "bytes;", len(rec["notes"]), "notes")
