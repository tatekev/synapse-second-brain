> **Work in progress.** Built nights and weekends with a team of AI agents. Expect rough edges.
>
> **Live demo (sample notes, no login, nothing saved):** https://synapse-demo.pages.dev

![Synapse on desktop](docs/screenshot-desktop.png)

**Run it:** `pip install -r requirements.txt`, then `python -m scripts.seed_demo` for sample notes, then `gunicorn app.main:app` (or `python -m flask --app app.main run`). Copy `.env.example` to `.env` and set `SYNAPSE_SECRET` for anything beyond local use. Tests: `./run_tests.sh`. License: MIT.

---

# Synapse

**The private feed for your brain.**

Text it a thought. It reads it, titles it, tags it, connects it to what you already
thought, and remembers it forever. Then ask it anything and it answers — from your own
notes, with citations.

Telegram bot + installable web app. One SQLite file. Yours, on your own hosting.

---

## What it does

**Capture anything, from anywhere**

| Send it | It does |
|---|---|
| a thought | titles, tags, classifies it (idea / question / decision / task…) |
| a link | fetches the page, extracts the article, summarizes it |
| a voice note | transcribes it (needs `OPENAI_API_KEY`) |
| a photo or screenshot | reads every word in it with Claude vision, describes it |
| a PDF or document | extracts the text, indexes the whole thing |
| a forward | keeps who it came from |
| "remind me Friday to…" | extracts the reminder and actually pings you Friday |

**Ask your brain anything**

`/ask what did I think about pricing?` — hybrid retrieval (BM25 + vectors, fused with
reciprocal rank fusion) pulls the relevant notes, Claude answers from *only those notes*,
with `[1]` citations you can tap to open the source. It will tell you when your notes
don't answer the question instead of making something up.

**Turn thoughts into output**

`/write post #startup` → a blog post in your voice, built from every note tagged
`#startup`. Formats: `post`, `essay`, `brief`, `deck`, `thread`, `memo`, `summary`,
`outline`. Selectors: `#tag`, `last 20`, `starred`, `this week`, or any topic.

**Things it does that you didn't ask for**

- **Auto-connections.** Every new note is linked to the older thoughts it resembles.
  You find out you've had the same idea four times.
- **Resurfacing.** A spaced-repetition-ish curve picks old notes worth re-meeting and
  sends one each morning. Plus "on this day."
- **Weekly letter.** Sunday morning: what you were *actually* preoccupied with, and a
  connection you probably missed. (Opt-in: unfinished-commitment nudge — see guilt mechanics.)
- **Theme momentum.** Which tags are heating up vs. going cold — and it only says so
  when the evidence is real, so the label means something.
- **Expand.** Tap ✍️ on any note: one implication you missed, one concrete next action,
  one honest objection.
- **Export.** One command, a zip of Markdown with frontmatter and `[[wikilinks]]` —
  drop it straight into Obsidian. No lock-in, ever.
- **Share links.** Any note or draft gets a clean public URL if you want one.
- **Offline capture.** The PWA queues thoughts typed with no signal.

---

## Personal defaults (AuDHD soften)

Streak counters and the weekly “unfinished commitment” digest line are **off** unless you set
`SYNAPSE_GUILT_MECHANICS=true`. Capture, search, themes, and resurfacing stay on — supportive
tool, not a coach that shames.

## Sharing (private by default)

Nothing you capture gets a public link. To share one note or output, open it in the web
app and tap **Create public link** (or `POST /api/notes/<id>/share`, `POST /api/outputs/<id>/share`).
**Stop sharing** (`DELETE` on the same URL) kills the link at once. Public pages at `/s/<id>`
escape titles, allowlist-sanitize the Markdown (no scripts, handlers, iframes, `javascript:` URLs)
and ship a script-blocking CSP plus `Cache-Control: no-store`. The service worker (`sw.js`, cache
`synapse-v2`) never caches `/s/` or `/auth/`, so a revoked link 404s even in your own browser. Notes captured before this change may still have links:
`python -m scripts.revoke_all_shares` shows how many, `--yes` revokes them all.

## Deploy in ~10 minutes

### 1. Make the bot

Message [@BotFather](https://t.me/BotFather) on Telegram → `/newbot` → copy the token.
Then message [@userinfobot](https://t.me/userinfobot) to get your numeric user ID.

### 2. Deploy

**Fly.io** (free tier, persistent volume, always-on):

```bash
fly launch --no-deploy            # accept the existing fly.toml
fly volumes create synapse_data --size 1
fly secrets set \
  TELEGRAM_BOT_TOKEN=... \
  ANTHROPIC_API_KEY=... \
  ALLOWED_TELEGRAM_IDS=your_numeric_id \
  SYNAPSE_SECRET=$(openssl rand -hex 32) \
  SYNAPSE_BASE_URL=https://your-app.fly.dev
fly deploy
```

**Railway / Render:** point it at the repo (it reads the `Dockerfile`), add the same env
vars, and attach a volume mounted at `/data`.

**Your own box:**

```bash
pip install -r requirements.txt
cp .env.example .env && $EDITOR .env
set -a && source .env && set +a
python -m app.main
```

### 3. Register the webhook

Visit `https://your-app.fly.dev/setup?key=YOUR_SYNAPSE_SECRET` once. It registers the Telegram webhook, installs
the slash-command menu, and prints your config so you can see what's on. The `key`
is required. Without it the page 404s, so a stranger cannot point the bot at another host.

### 4. Say hello

Message your bot `/start`. It replies with a login link for the web app — open it on your
phone and **Add to Home Screen** to install it.

> ⚠️ **Mount a volume at `/data`.** Without it, your brain is deleted on every redeploy.

---

## Cost

| | |
|---|---|
| Hosting | $0 on Fly/Railway free tier |
| Claude API | ~$0.50–3/month at a few dozen notes a day (Haiku does the indexing, Sonnet only writes and answers) |
| Voyage embeddings | free tier covers ~200M tokens — effectively free at personal scale |
| Whisper (voice) | ~$0.006/min, only if you send voice notes |

Everything except the Telegram token is optional. With no `ANTHROPIC_API_KEY` at all,
capture and full-text search still work.

---

## How it's built

```
app/
  main.py        Flask: Telegram webhook + JSON API + PWA
  telegram.py    the bot — commands, media, inline buttons, HTML rendering
  ingest.py      capture pipeline: text/link/voice/image/PDF → note
  search.py      hybrid retrieval, IDF term extraction, connection scoring
  brain.py       ask, write, themes, resurface, digest, stats, export
  llm.py         Anthropic client (no SDK) + every prompt
  embeddings.py  Voyage / OpenAI / local fallback
  db.py          SQLite schema, FTS5, vector blobs
  scheduler.py   reminders, morning resurfacing, weekly digest
  static/        the whole web app, one file
```

Design choices worth knowing:

- **SQLite, one file.** Backing up your entire brain is `cp synapse.db`. FTS5 for keyword,
  float32 blobs for vectors, cosine in numpy. This is fast well past 100k notes.
- **Retrieval degrades, never fails.** No embeddings key? BM25 over IDF-weighted
  distinctive terms carries it. API down? Capture falls back to heuristic tagging and the
  note is still saved and searchable. Nothing you send is ever lost to an outage.
- **Connections are scored on an absolute scale**, not normalised per-note — so the
  threshold means something and "no connections" is a real answer. Tuned to ~92%
  precision@3 on a reference corpus (see `SYNAPSE_AUTOLINK`).
- **No SDK dependencies for the LLM.** One `httpx.post`. Fewer things to break.

## Tests

```bash
./run_tests.sh     # 227 tests, no keys or network required
```

- `test_smoke` — capture, search, connections, selectors, export, the whole HTTP API
- `test_llm_paths` — every Claude-dependent path against a mocked transport, including
  what happens when the API returns a 529
- `test_telegram` — realistic Telegram payloads through the real handler: auth gating,
  every media type, every command, callbacks, the webhook, reminders
- `test_security` — share page escaping/sanitizing, opt-in + revocable share links, and no
  `temperature`/`top_p`/`top_k` on `claude-sonnet-5*` (the live API rejects them)

## Try it before wiring anything up

```bash
python -m scripts.seed_demo   # 20 realistic notes + connections
python -m app.main            # then open the printed /auth/... link
```

## Upgrading search later

Add `VOYAGE_API_KEY` and run `python -m app.reindex`. Every note is re-embedded in place;
nothing else changes.
