"""The repeat-mistake checker fails on the old code and passes on this tree.

    python -m tests.test_checks
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scripts import check_repeat_mistakes as chk  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


# Snippets copied from the code as it was when these bugs were open.
PAST_SAMPLING = 'payload = {"model": "claude-sonnet-5", "temperature": 0.7, "top_p": 0.9, "top_k": 5}\n'
PAST_DELETE = 'db.ex("DELETE FROM notes WHERE id=?", (payload,))\n'
PAST_STAR = 'db.ex("UPDATE notes SET starred=? WHERE id=?", (new, payload))\n'
PAST_MINT = (
    "def _share_state():\n"
    "    sid = db.new_id(9)\n"
    "    db.ex('UPDATE notes SET share_id=? WHERE id=?', (sid, 1))\n"
)
PAST_INSERT = 'db.ex("INSERT INTO notes(user_id, share_id) VALUES(?,?)", (1, db.new_id(6)))\n'
PAST_SW = "const CACHE = 'synapse-v1';\nconst NEVER_CACHE = [];\n"
PAST_SHARE = 'def share(share_id):\n    return f"<h1>{row[\'title\']}</h1>{row[\'body\']}"\n'
PAST_SETUP = "def setup():\n    hook = telegram.set_webhook(base)\n    return hook\n"


def main():
    print("\n— checker rejects the old mistakes —")
    check("sampling keys outside llm.py", bool(chk.sampling_hits(PAST_SAMPLING)))
    check("delete without an owner", bool(chk.note_write_hits(PAST_DELETE)))
    check("star without an owner", bool(chk.note_write_hits(PAST_STAR)))
    check("share id minted in the handler", bool(chk.stray_share_mints(PAST_MINT)))
    check("insert that publishes on capture", bool(chk.public_inserts(PAST_INSERT)))
    check("service worker that cached /s/", bool(chk.sw_problems(PAST_SW)))
    check("share page that prints raw note text", bool(chk.share_renderer_problems(PAST_SHARE)))
    check("setup with no secret", bool(chk.setup_problems(PAST_SETUP)))

    print("\n— checker accepts this tree —")
    errors = chk.collect()
    check("repo passes", not errors, "\n".join(errors[:8]))

    print(f"\n{'='*54}\n  {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("  failing: " + ", ".join(FAIL))
    print("=" * 54)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
