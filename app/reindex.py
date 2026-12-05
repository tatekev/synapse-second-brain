"""Re-embed and re-index every note. Run after adding VOYAGE_API_KEY/OPENAI_API_KEY.

    python -m app.reindex
"""
from . import db, embeddings

def main():
    db.init_db()
    rows = db.q("SELECT id,title,summary,body FROM notes", ())
    print(f"reindexing {len(rows)} notes with {embeddings.model_name()}")
    B = 32
    for i in range(0, len(rows), B):
        batch = rows[i:i + B]
        texts = [f"{r['title']}\n{r['summary'] or ''}\n{(r['body'] or '')[:6000]}" for r in batch]
        vecs = embeddings.embed(texts)
        for r, v in zip(batch, vecs):
            db.ex("UPDATE notes SET embedding=?, embed_model=? WHERE id=?",
                  (db.vec_to_blob(v), embeddings.model_name(), r["id"]))
            db.fts_index(r["id"], r["title"], r["body"], " ".join(db.note_tags(r["id"])))
        print(f"  {min(i+B, len(rows))}/{len(rows)}")
    print("done")

if __name__ == "__main__":
    main()
