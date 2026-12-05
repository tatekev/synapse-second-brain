"""Exercise every LLM-dependent path with a mocked Anthropic transport.

Real API calls need a key; this proves the plumbing around them is correct —
request shape, JSON salvage, prefill handling, citation rendering, reminder
extraction, vision payloads, and graceful failure when the API errors.

    python -m tests.test_llm_paths
"""
import base64
import json
import os
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="synapse-llm-")
os.environ["SYNAPSE_DATA_DIR"] = TMP
os.environ["SYNAPSE_DB"] = os.path.join(TMP, "t.db")
os.environ["ANTHROPIC_API_KEY"] = "sk-test-fake"
os.environ["SYNAPSE_SCHEDULER"] = "0"
os.environ["SYNAPSE_MODEL_SMART"] = "claude-sonnet-5"   # what production runs
os.environ["SYNAPSE_MODEL_FAST"] = "claude-haiku-4-5"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import brain, config, db, ingest, llm, telegram  # noqa: E402

PASS, FAIL = [], []
CALLS = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  ok   " if cond else "  FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))


def fake_post(payload, timeout=120.0):
    """Stand in for the real /v1/messages endpoint."""
    CALLS.append(payload)
    msgs = payload["messages"]
    prefilled = len(msgs) > 1 and msgs[-1]["role"] == "assistant"
    user = msgs[0]["content"]
    text = " ".join(b.get("text", "") for b in user if b.get("type") == "text") \
        if isinstance(user, list) else str(user)

    if prefilled:  # a JSON request — reply as if prefilled with "{"
        if "intent" in text:
            body = '"intent":"ask","confidence":0.9}'
        else:
            body = json.dumps({
                "title": "Three-tier pricing beats two",
                "summary": "The middle tier works as a decoy.",
                "tags": [{"name": "pricing", "kind": "topic"},
                         {"name": "startup", "kind": "topic"}],
                "kind": "idea", "mood": "curious", "entities": ["Marcus"],
                "reminder": {"text": "send the budget", "when": "tomorrow at 9am"},
                "expansion": "Only works if the top tier is actually better.",
            })[1:]  # drop leading brace, the prefill supplies it
        return {"content": [{"type": "text", "text": body}]}

    if "TRANSCRIPT" in text:
        return {"content": [{"type": "text",
                             "text": "TRANSCRIPT: Budget memo 40k\nDESCRIPTION: A screenshot."}]}
    if "their_notes" in text or "with [n] citations" in text:
        return {"content": [{"type": "text",
                             "text": "You've circled pricing three times [1], and each time you "
                                     "landed on tiering [2]."}]}
    return {"content": [{"type": "text", "text": "# Draft\n\nSome written output."}]}


llm._post = fake_post


def main():
    db.init_db()
    uid = db.get_or_create_user("999", "alex")["id"]

    print("\n— enrichment —")
    n = ingest.capture(uid, text="Pricing: three tiers beats two. Remind me tomorrow at 9am "
                                 "to send the budget.", source="test")
    check("llm title used", n["title"] == "Three-tier pricing beats two", n["title"])
    check("llm summary used", n["summary"] == "The middle tier works as a decoy.")
    check("llm tags used", set(n["tags"]) == {"pricing", "startup"}, str(n["tags"]))
    check("llm kind promoted", n["kind"] == "idea", n["kind"])
    check("entities stored", n["meta"].get("entities") == ["Marcus"])
    check("expansion stored", "top tier" in (n["meta"].get("expansion") or ""))
    check("reminder extracted", bool(n["_extra"].get("reminder")), str(n["_extra"]))
    check("reminder row written",
          db.q1("SELECT COUNT(*) c FROM reminders WHERE user_id=?", (uid,))["c"] == 1)
    check("json prefill used (assistant '{' turn sent)",
          any(m["messages"][-1].get("content") == "{" for m in CALLS))
    check("fast model used for enrichment", CALLS[0]["model"] == config.MODEL_FAST,
          CALLS[0]["model"])

    print("\n— ask / citations —")
    ingest.capture(uid, text="Pricing again: tiering is the whole game.", source="test")
    res = brain.ask(uid, "what do I think about pricing?")
    check("answer text returned", "[1]" in res["answer"])
    check("citations returned", len(res["citations"]) >= 1)
    check("smart model used for answering",
          any(c["model"] == config.MODEL_SMART for c in CALLS))
    check("system prompt sent", any("system" in c for c in CALLS))
    check("answer persisted to chat",
          db.q1("SELECT COUNT(*) c FROM chats WHERE user_id=? AND role='assistant'",
                (uid,))["c"] == 1)

    print("\n— write —")
    out = brain.write(uid, "post", "#pricing")
    check("write returns content", "Draft" in (out.get("content") or ""), str(out)[:120])
    check("write persisted", db.q1("SELECT COUNT(*) c FROM outputs", ())["c"] == 1)
    check("write records source notes",
          len(json.loads(db.q1("SELECT note_ids FROM outputs", ())["note_ids"])) >= 1)
    check("unknown format falls back", "content" in brain.write(uid, "nonsense", "#pricing"))

    print("\n— vision —")
    png = base64.b64decode(
        b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
    img = ingest.capture(uid, file_bytes=png, file_name="shot.png", mime="image/png",
                         caption="from the dean", source="test")
    check("image ingested", img["kind"] == "image")
    check("vision text captured", "TRANSCRIPT" in img["body"], img["body"][:80])
    check("caption preserved", "from the dean" in img["body"])
    vision_call = [c for c in CALLS if isinstance(c["messages"][0]["content"], list)
                   and any(b.get("type") == "image" for b in c["messages"][0]["content"])]
    check("image block sent to api", len(vision_call) == 1)
    check("image sent as base64 source",
          vision_call and vision_call[0]["messages"][0]["content"][0]["source"]["type"] == "base64")

    print("\n— routing —")
    r = llm.route_query("what did I say about pricing?")
    check("router parses prefilled json", r.get("intent") == "ask", str(r))

    print("\n— json salvage —")
    check("salvage plain", llm._salvage_json('{"a":1}')["a"] == 1)
    check("salvage fenced", llm._salvage_json('```json\n{"a":2}\n```')["a"] == 2)
    check("salvage with prose", llm._salvage_json('Sure! {"a":3} hope that helps')["a"] == 3)
    check("salvage array", llm._salvage_json('[1,2,3]') == [1, 2, 3])

    print("\n— graceful degradation —")
    def boom(payload, timeout=120.0):
        raise RuntimeError("anthropic 529: overloaded")
    llm._post = boom
    n2 = ingest.capture(uid, text="An overloaded-API thought about budgets and deans.",
                        source="test")
    check("capture survives api failure", n2["id"] > 0)
    check("fallback title generated", bool(n2["title"]))
    check("fallback tags generated", len(n2["tags"]) > 0, str(n2["tags"]))
    check("note still searchable after failure",
          len(__import__("app.search", fromlist=["x"]).hybrid(uid, "deans")) >= 1)
    llm._post = fake_post

    print("\n— sampling params vs model —")
    smart = [c for c in CALLS if c["model"].startswith("claude-sonnet-5")]
    check("smart-model calls recorded", len(smart) >= 3, str(len(smart)))
    check("no temperature/top_p/top_k on claude-sonnet-5*",
          not any(k in c for c in smart for k in ("temperature", "top_p", "top_k")),
          str([sorted(c) for c in smart]))
    fast = [c for c in CALLS if c["model"] == config.MODEL_FAST]
    check("fast (haiku) calls keep temperature", fast and all("temperature" in c for c in fast))

    print("\n— telegram rendering of a real answer —")
    html = telegram.md_to_html(res["answer"])
    check("citation markers survive html conversion", "[1]" in html)
    check("no unescaped angle brackets", "<script" not in html)

    print(f"\n{'='*54}\n  {len(PASS)} passed, {len(FAIL)} failed")
    if FAIL:
        print("  failing: " + ", ".join(FAIL))
    print("=" * 54)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
