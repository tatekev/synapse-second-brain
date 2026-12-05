"""Fail the build when a known mistake class shows up again.

Each check names the fix in its message. Run from the repo root:

    python3 scripts/check_repeat_mistakes.py

The functions take source text so a test can show they reject the old code.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"

SAMPLING_KEY = re.compile(r"""['"](temperature|top_p|top_k)['"]""")
NOTE_WRITE = re.compile(r"DELETE\s+FROM\s+notes\b|UPDATE\s+notes\s+SET\s+starred\b", re.I)
STRAY_MINT = re.compile(r"(share_id\s*=\s*.*new_id|sid\s*=\s*.*new_id|new_id\s*\(.*share)")
INSERT_SHARE = re.compile(
    r"INSERT\s+INTO\s+(?:notes|outputs)\s*\([^)]*share_id",
    re.I,
)
SW_NEEDLES = (
    r"/^\/s\//",
    r"/^\/auth\//",
    r"/^\/api\/(notes|outputs)\/\d+\/share$/",
    r"/^\/api\/export$/",
)


def sampling_hits(text: str) -> list[str]:
    """Quoted sampling keys belong in app/llm.py, inside build_payload."""
    return [f"{i}: {line.strip()}"
            for i, line in enumerate(text.splitlines(), 1)
            if SAMPLING_KEY.search(line)]


def note_write_hits(text: str) -> list[str]:
    """Deleting or starring a note goes through db.delete_note / db.toggle_star."""
    return [f"{i}: {line.strip()}"
            for i, line in enumerate(text.splitlines(), 1)
            if NOTE_WRITE.search(line)]


def stray_share_mints(text: str) -> list[str]:
    """Only _mint_share_id may draw a new share id."""
    body = re.sub(r"def _mint_share_id\b.*?(?=\ndef |\Z)", "", text, flags=re.S)
    return [f"{i}: {line.strip()}"
            for i, line in enumerate(body.splitlines(), 1)
            if STRAY_MINT.search(line)]


def public_inserts(text: str) -> list[str]:
    """An INSERT that names share_id has to pass None. Sharing is a later POST."""
    hits = []
    for m in INSERT_SHARE.finditer(text):
        window = text[m.start():m.start() + 600]
        if re.search(r"\bNone\b", window):
            continue
        hits.append(window.strip().splitlines()[0][:160])
    return hits


def sw_problems(text: str) -> list[str]:
    """The service worker must not store share pages, login links, or the export."""
    missing = [n for n in SW_NEEDLES if n not in text]
    if "const CACHE" not in text:
        missing.append("const CACHE")
    if re.search(r"const CACHE\s*=\s*'synapse-v1'", text):
        missing.append("cache name is still synapse-v1, which stored /s/ and /auth/")
    return missing


def share_renderer_problems(text: str) -> list[str]:
    m = re.search(r"^def share\(.*?(?=^def |\Z)", text, flags=re.S | re.M)
    if not m:
        return ["share() is missing. Public pages have to go through it."]
    body = m.group(0)
    problems = []
    if "markdown_to_safe_html" not in body:
        problems.append("share() must call sanitize.markdown_to_safe_html on the body")
    if "html.escape" not in body:
        problems.append("share() must html.escape the title")
    if "_shared_item" not in body:
        problems.append("share() must resolve the id through _shared_item, which drops revoked and ambiguous ids")
    return problems


def setup_problems(text: str) -> list[str]:
    m = re.search(r"^def setup\(.*?(?=^def |\Z)", text, flags=re.S | re.M)
    if not m:
        return ["setup() is missing"]
    body = m.group(0)
    if "_secret_matches" not in body:
        return ["setup() must call _secret_matches before it registers a webhook"]
    hook = body.find("set_webhook")
    if hook != -1 and body.find("_secret_matches") > hook:
        return ["setup() checks the secret after set_webhook. Check it first."]
    return []


def _py_files() -> list[Path]:
    return [p for p in (ROOT / "app").rglob("*.py")] + [p for p in (ROOT / "scripts").rglob("*.py")]


def collect() -> list[str]:
    errors: list[str] = []
    for path in _py_files():
        text = path.read_text()
        rel = path.relative_to(ROOT).as_posix()
        if rel != "app/llm.py":
            for hit in sampling_hits(text):
                errors.append(
                    f"{rel}:{hit} — put sampling params in llm.build_payload, not in this payload"
                )
        if rel != "app/db.py":
            for hit in note_write_hits(text):
                errors.append(
                    f"{rel}:{hit} — call db.delete_note or db.toggle_star so the write names user_id"
                )
        for hit in stray_share_mints(text):
            errors.append(f"{rel}:{hit} — mint share ids only in main._mint_share_id")
        for hit in public_inserts(text):
            errors.append(f"{rel}: {hit} — INSERT share_id must pass None. POST /share turns a link on.")
    sw = (APP / "static" / "sw.js").read_text()
    for problem in sw_problems(sw):
        errors.append(f"app/static/sw.js: missing {problem}. Keep /s/, /auth/, share, and export off the cache.")
    main = (APP / "main.py").read_text()
    for problem in share_renderer_problems(main):
        errors.append(f"app/main.py: {problem}")
    for problem in setup_problems(main):
        errors.append(f"app/main.py: {problem}")
    db = (APP / "db.py").read_text()
    for name in ("def release_share", "def delete_note", "def toggle_star", "revoked_shares"):
        if name not in db:
            errors.append(f"app/db.py: missing {name}. That helper is what keeps the old mistake from coming back.")
    return errors


def main() -> int:
    errors = collect()
    if errors:
        print(f"{len(errors)} repeat-mistake check(s) failed:")
        for e in errors:
            print(" ", e)
        return 1
    print("repeat-mistake checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
