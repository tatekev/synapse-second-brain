"""Revoke every existing public share link (opt-in; nothing happens without --yes).

Before the private-by-default change, every note and output got a public /s/<id>
link at capture. New items no longer do, but old ones keep their links until you
run this. Dry run by default: it only prints how many links exist.

    python -m scripts.revoke_all_shares            # dry run: counts only
    python -m scripts.revoke_all_shares --yes      # clear every share_id

Uses the same DB as the app (SYNAPSE_DB / SYNAPSE_DATA_DIR). Share ids are never
printed. Revoked links 404 immediately; you can re-share any item from the web app.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, db  # noqa: E402


def counts() -> dict:
    return {t: db.q1(f"SELECT COUNT(*) c FROM {t} WHERE share_id IS NOT NULL", ())["c"]
            for t in ("notes", "outputs")}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    db.init_db()
    before = counts()
    print(f"db: {config.DB_PATH}")
    print(f"public links now: notes={before['notes']} outputs={before['outputs']}")
    if "--yes" not in argv:
        print("dry run: nothing changed. Re-run with --yes to revoke them all.")
        return 0
    for t in ("notes", "outputs"):
        for row in db.q(f"SELECT share_id FROM {t} WHERE share_id IS NOT NULL"):
            db.release_share(row["share_id"])
    after = counts()
    print(f"revoked. public links now: notes={after['notes']} outputs={after['outputs']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
