"""Thin Anthropic client (no SDK — just httpx) plus every prompt Synapse uses.

Everything degrades gracefully: if ANTHROPIC_API_KEY is missing, enrichment falls
back to fast heuristics so capture never breaks.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

import httpx

from . import config

API_VERSION = "2023-06-01"
_STOP = {
    "the", "a", "an", "and", "or", "but", "if", "then", "of", "to", "in", "on", "for",
    "with", "is", "are", "was", "were", "be", "been", "it", "this", "that", "these",
    "those", "i", "you", "we", "they", "he", "she", "my", "your", "our", "their", "at",
    "as", "by", "from", "so", "just", "about", "into", "than", "too", "very", "can",
    "will", "would", "could", "should", "do", "does", "did", "have", "has", "had",
    "not", "no", "up", "out", "get", "got", "like", "what", "when", "how", "why",
}


class LLMUnavailable(RuntimeError):
    pass


def available() -> bool:
    return bool(config.ANTHROPIC_API_KEY)


# Models that reject sampling parameters outright (live API answers 400 when
# temperature/top_p/top_k are present). Matched by prefix so dated/variant names
# (claude-sonnet-5-20260101, claude-sonnet-5-latest, ...) are covered too.
NO_SAMPLING_PREFIXES = ("claude-sonnet-5",)
SAMPLING_KEYS = ("temperature", "top_p", "top_k")


def accepts_sampling(model: str | None) -> bool:
    return not (model or "").strip().lower().startswith(NO_SAMPLING_PREFIXES)


def build_payload(model: str, messages: list, max_tokens: int, system: str = "",
                  **sampling: Any) -> dict:
    """The one place every Messages API request body is assembled.

    Sampling params (temperature/top_p/top_k) are only included for models that
    accept them, so no call site can send a payload the live API rejects.
    """
    payload: dict[str, Any] = {"model": model, "max_tokens": max_tokens, "messages": messages}
    if system:
        payload["system"] = system
    if accepts_sampling(model):
        for k in SAMPLING_KEYS:
            if sampling.get(k) is not None:
                payload[k] = sampling[k]
    return payload


def _strip_unsupported(payload: dict) -> dict:
    """Last line of defence for any payload built elsewhere."""
    if not accepts_sampling(payload.get("model")):
        payload = {k: v for k, v in payload.items() if k not in SAMPLING_KEYS}
    return payload


def _post(payload: dict, timeout: float = 120.0) -> dict:
    payload = _strip_unsupported(payload)
    if not available():
        raise LLMUnavailable("ANTHROPIC_API_KEY is not set")
    headers = {
        "x-api-key": config.ANTHROPIC_API_KEY,
        "anthropic-version": API_VERSION,
        "content-type": "application/json",
    }
    with httpx.Client(timeout=timeout) as c:
        r = c.post(f"{config.ANTHROPIC_BASE}/v1/messages", headers=headers, json=payload)
        if r.status_code >= 400:
            raise RuntimeError(f"anthropic {r.status_code}: {r.text[:400]}")
        return r.json()


def complete(
    prompt: str | list,
    system: str = "",
    model: str | None = None,
    max_tokens: int = 1600,
    temperature: float = 0.4,
) -> str:
    content = prompt if isinstance(prompt, list) else [{"type": "text", "text": prompt}]
    payload = build_payload(model or config.MODEL_SMART,
                            [{"role": "user", "content": content}],
                            max_tokens, system, temperature=temperature)
    data = _post(payload)
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()


def complete_json(prompt: str | list, system: str = "", model: str | None = None,
                  max_tokens: int = 1200) -> Any:
    """Ask for JSON and actually get JSON back (prefill + salvage)."""
    content = prompt if isinstance(prompt, list) else [{"type": "text", "text": prompt}]
    payload = build_payload(model or config.MODEL_FAST,
                            [{"role": "user", "content": content},
                             {"role": "assistant", "content": "{"}],
                            max_tokens, system, temperature=0)
    data = _post(payload)
    raw = "{" + "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    return _salvage_json(raw)


def _salvage_json(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-z]*\n?", "", raw)
        raw = re.sub(r"```$", "", raw).strip()
    try:
        return json.loads(raw)
    except Exception:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = raw.find(opener), raw.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(raw[i:j + 1])
            except Exception:
                continue
    raise ValueError(f"could not parse JSON from: {raw[:200]}")


# ------------------------------------------------------------------ enrichment

ENRICH_SYSTEM = """You are the indexing engine for a personal thought-capture system.
The user fires raw thoughts, links, voice notes and screenshots at you all day. Your job
is to make each one findable and useful later. Be precise, never verbose, never flattering.
Write in the user's own register — if they wrote a fragment, keep it a fragment."""

ENRICH_PROMPT = """Analyse this captured item and return JSON.

<captured kind="{kind}"{src}>
{text}
</captured>

Return exactly this shape:
{{
  "title": "a specific 3-8 word title. no generic words like 'Note' or 'Thoughts'",
  "summary": "one sentence, <=25 words, capturing the actual point. omit if the item is already one short line",
  "tags": [{{"name":"lowercase-hyphenated","kind":"topic|person|project|place|entity"}}],
  "kind": "note|idea|task|question|quote|link|reference|feeling|decision",
  "mood": "curious|excited|frustrated|anxious|neutral|reflective|determined",
  "entities": ["proper nouns worth remembering"],
  "reminder": {{"text":"what to be reminded of","when":"natural language time phrase"}} or null,
  "expansion": "optional: one sharp observation, connection, or question this raises. <=30 words. null if nothing genuinely useful to add"
}}

Rules:
- 2-5 tags. Prefer tags the user would plausibly reuse across many notes.
- Only set "reminder" if the text actually asks to be reminded or states a deadline.
- "expansion" should earn its place. Null is a fine answer.
- Output JSON only."""


def enrich(text: str, kind: str = "note", source_url: str = "") -> dict:
    """Title + tags + summary + reminder detection for a captured item."""
    text = (text or "").strip()
    if not text:
        return _enrich_fallback("", kind)
    if not available():
        return _enrich_fallback(text, kind)
    src = f' source="{source_url}"' if source_url else ""
    try:
        data = complete_json(
            ENRICH_PROMPT.format(kind=kind, src=src, text=text[:14000]),
            system=ENRICH_SYSTEM,
            model=config.MODEL_FAST,
        )
    except Exception:
        return _enrich_fallback(text, kind)
    if not isinstance(data, dict):
        return _enrich_fallback(text, kind)
    data.setdefault("title", _fallback_title(text))
    data.setdefault("tags", [])
    data.setdefault("kind", kind)
    return data


def _fallback_title(text: str) -> str:
    first = (text.strip().splitlines() or [""])[0].strip()
    first = re.sub(r"\s+", " ", first)
    if len(first) > 68:
        first = first[:65].rsplit(" ", 1)[0] + "…"
    return first or "Untitled"


def _enrich_fallback(text: str, kind: str) -> dict:
    words = re.findall(r"[a-zA-Z][a-zA-Z'-]{2,}", text.lower())
    freq: dict[str, int] = {}
    for w in words:
        if w in _STOP:
            continue
        freq[w] = freq.get(w, 0) + 1
    hashtags = [h.lower() for h in re.findall(r"#(\w[\w-]*)", text)]
    top = [w for w, _ in sorted(freq.items(), key=lambda kv: -kv[1])[:4]]
    names = list(dict.fromkeys(hashtags + top))[:4]
    return {
        "title": _fallback_title(text),
        "summary": None,
        "tags": [{"name": n, "kind": "topic"} for n in names],
        "kind": kind,
        "mood": "neutral",
        "entities": [],
        "reminder": None,
        "expansion": None,
    }


# ------------------------------------------------------------------ RAG

ANSWER_SYSTEM = """You are the user's own memory, speaking back to them.

You answer ONLY from the notes provided. These are things the user themselves wrote or
saved — treat them as the authority on what the user thinks.

Rules:
- Cite with [n] markers matching the note numbers. Every factual claim gets a citation.
- If the notes don't answer the question, say so plainly and say what IS there instead.
  Never invent a note.
- Speak to them directly and warmly, but do not flatter or pad. No "Great question!".
- Surface patterns they may not have noticed: contradictions between notes, an idea they
  keep circling, a question they asked months ago and later answered.
- Quote their own phrasing when it's better than yours.
- Be concise. 2-6 sentences unless the question genuinely needs more."""


def answer(question: str, notes: list[dict], history: list[dict] | None = None) -> str:
    if not notes:
        return ("Nothing in your brain matches that yet. Send me a thought about it and "
                "it'll be here next time you ask.")
    blocks = []
    for i, n in enumerate(notes, 1):
        when = n.get("when", "")
        tags = ", ".join(n.get("tags", []))
        blocks.append(
            f"[{i}] {when} | {n.get('title','')}"
            + (f" | tags: {tags}" if tags else "")
            + f"\n{(n.get('body') or '')[:2400]}"
        )
    convo = ""
    if history:
        turns = "\n".join(f"{h['role']}: {h['content'][:500]}" for h in history[-6:])
        convo = f"\n<recent_conversation>\n{turns}\n</recent_conversation>\n"
    prompt = (
        f"<their_notes>\n" + "\n\n---\n\n".join(blocks) + "\n</their_notes>\n"
        + convo
        + f"\n<question>{question}</question>\n\nAnswer from their notes, with [n] citations."
    )
    return complete(prompt, system=ANSWER_SYSTEM, model=config.MODEL_SMART,
                    max_tokens=1400, temperature=0.3)


# ------------------------------------------------------------------ output engine

FORMATS = {
    "post": "a blog post with a real hook, subheadings, and a closing that lands. 600-900 words.",
    "essay": "a personal essay with one clear argument, in first person. 800-1200 words.",
    "brief": "a one-page project brief: Problem, Why now, Approach, Open questions, Next steps.",
    "deck": "a slide outline: 8-12 slides, each with a title line and 2-4 tight bullets. Use '## Slide N — Title'.",
    "thread": "a 6-10 post social thread. Each post <=270 chars, numbered, first one is the hook.",
    "memo": "an internal memo: context, recommendation, rationale, risks, ask.",
    "summary": "a tight synthesis of what these notes collectively say. Lead with the through-line.",
    "outline": "a structured outline with nested bullets, ready to be written from.",
}

WRITE_SYSTEM = """You turn a person's raw private notes into finished writing.

Hard rules:
- Everything you write must trace back to their notes. You may connect, structure, sharpen,
  and extrapolate a step — you may not invent facts, statistics, quotes, or events.
- Write in THEIR voice. Study the phrasing in the notes and match its register, rhythm, and
  vocabulary. If they write in fragments, don't smooth them into corporate prose.
- No filler openings ("In today's fast-paced world"), no throat-clearing, no LLM tells.
- If the notes are too thin to support the format, say so in one line at the top, then do
  the best honest version.
- Output clean Markdown. No preamble, no "Here's your post:"."""


def write_output(kind: str, notes: list[dict], instruction: str = "") -> str:
    spec = FORMATS.get(kind, FORMATS["summary"])
    blocks = []
    for i, n in enumerate(notes, 1):
        blocks.append(f"[{i}] {n.get('when','')} — {n.get('title','')}\n{(n.get('body') or '')[:3000]}")
    extra = f"\n<extra_instruction>{instruction}</extra_instruction>\n" if instruction else ""
    prompt = (
        "<notes>\n" + "\n\n---\n\n".join(blocks) + "\n</notes>\n" + extra
        + f"\nTurn these notes into {spec}"
    )
    return complete(prompt, system=WRITE_SYSTEM, model=config.MODEL_SMART,
                    max_tokens=4000, temperature=0.7)


DIGEST_SYSTEM = """You write a short weekly letter to someone about their own mind.

You see everything they captured this week. Your job is to reflect it back with insight,
not to summarize mechanically. Find:
- the through-line: what were they actually preoccupied with?
- a connection they probably didn't make between two notes
- one question worth sitting with

Warm, sharp, brief. Under 250 words. Markdown. Address them as "you". Never flatter.
Do not use headers larger than ###."""

DIGEST_SYSTEM_GUILT = """You write a short weekly letter to someone about their own mind.

You see everything they captured this week. Your job is to reflect it back with insight,
not to summarize mechanically. Find:
- the through-line: what were they actually preoccupied with?
- a connection they probably didn't make between two notes
- something they said they'd do and haven't mentioned since (curiosity, not accountability)
- one question worth sitting with

Warm, sharp, brief. Under 250 words. Markdown. Address them as "you". Never flatter.
Do not use headers larger than ###."""


def digest(notes: list[dict], period: str = "this week") -> str:
    blocks = [f"- {n.get('when','')} [{n.get('kind','note')}] {n.get('title','')}: "
              f"{(n.get('summary') or n.get('body') or '')[:400]}" for n in notes]
    prompt = (f"Notes captured {period} ({len(notes)} total):\n\n" + "\n".join(blocks)
              + f"\n\nWrite the letter about {period}.")
    system = DIGEST_SYSTEM_GUILT if config.GUILT_MECHANICS else DIGEST_SYSTEM
    return complete(prompt, system=system, model=config.MODEL_SMART,
                    max_tokens=900, temperature=0.7)


def connection_reason(a: dict, b: dict) -> str:
    """One line on why two notes are related."""
    try:
        return complete(
            f"Note A: {a.get('title')} — {(a.get('body') or '')[:600]}\n\n"
            f"Note B: {b.get('title')} — {(b.get('body') or '')[:600]}\n\n"
            "In ONE clause (max 12 words), what connects these two notes? "
            "Be specific about the shared idea, not generic. No preamble.",
            model=config.MODEL_FAST, max_tokens=60, temperature=0.2,
        ).strip().strip('".')
    except Exception:
        return ""


def describe_image(image_b64: str, media_type: str, caption: str = "") -> str:
    """OCR + describe an image using Claude vision."""
    cap = f"\nThe user's caption: {caption}" if caption else ""
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": image_b64}},
        {"type": "text", "text":
            "This image was saved to a personal knowledge base." + cap + "\n\n"
            "Return two parts:\n"
            "TRANSCRIPT: every piece of legible text in the image, verbatim, preserving structure. "
            "If there is no text, write 'none'.\n"
            "DESCRIPTION: 1-3 sentences on what this is and why someone would save it.\n"
            "No other commentary."},
    ]
    return complete(content, model=config.MODEL_SMART, max_tokens=2000, temperature=0.1)


def route_query(text: str) -> dict:
    """Decide whether a bare message is a capture or a question about the archive."""
    if not available():
        return {"intent": "capture"}
    try:
        return complete_json(
            f"Message sent to a personal note-capture bot:\n\n{text[:1500]}\n\n"
            'Is the user CAPTURING a thought, or ASKING about things they saved before?\n'
            'Return {"intent":"capture"|"ask","confidence":0-1}. '
            'Default to capture when ambiguous — capture is cheap, a wrong "ask" loses a thought. '
            'Only choose "ask" for clear questions directed at the archive '
            '("what did I say about X", "find my notes on Y", "when did I write about Z").',
            model=config.MODEL_FAST, max_tokens=100,
        )
    except Exception:
        return {"intent": "capture"}
