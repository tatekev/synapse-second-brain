"""Configuration. Everything comes from env vars with sane defaults."""
import os
import secrets
from pathlib import Path

def _b(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("SYNAPSE_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
(DATA_DIR / "files").mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.environ.get("SYNAPSE_DB", DATA_DIR / "synapse.db"))
FILES_DIR = DATA_DIR / "files"

APP_NAME = os.environ.get("SYNAPSE_APP_NAME", "Synapse")
TAGLINE = os.environ.get("SYNAPSE_TAGLINE", "The private feed for your brain")

# Public base URL of the deployment (used for magic links + webhook registration)
BASE_URL = os.environ.get("SYNAPSE_BASE_URL", "http://localhost:8080").rstrip("/")
# No hardcoded fallback: set SYNAPSE_SECRET in production. If it is missing, a random key is
# generated for this process only (links and the Telegram webhook secret reset on restart).
SECRET_KEY = os.environ.get("SYNAPSE_SECRET") or secrets.token_hex(32)
PORT = int(os.environ.get("PORT", "8080"))

# --- Telegram ---
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", SECRET_KEY[:32] or "synapse-hook")
# Comma separated telegram user ids allowed to use the bot. Empty = first user to
# talk to the bot claims it, everyone after is rejected. This is YOUR brain.
ALLOWED_TELEGRAM_IDS = [
    s.strip() for s in os.environ.get("ALLOWED_TELEGRAM_IDS", "").split(",") if s.strip()
]

# --- LLM ---
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_BASE = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
MODEL_SMART = os.environ.get("SYNAPSE_MODEL_SMART", "claude-sonnet-5")
MODEL_FAST = os.environ.get("SYNAPSE_MODEL_FAST", "claude-haiku-4-5")

# --- Embeddings (optional; hybrid search degrades gracefully without them) ---
VOYAGE_API_KEY = os.environ.get("VOYAGE_API_KEY", "")
VOYAGE_MODEL = os.environ.get("VOYAGE_MODEL", "voyage-3.5-lite")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_EMBED_MODEL = os.environ.get("OPENAI_EMBED_MODEL", "text-embedding-3-small")

# --- Transcription (voice notes) ---
# Uses OpenAI Whisper API if OPENAI_API_KEY is set; otherwise stores the audio and
# tells you it couldn't transcribe. Set SYNAPSE_TRANSCRIBE=off to skip entirely.
TRANSCRIBE = os.environ.get("SYNAPSE_TRANSCRIBE", "auto")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "whisper-1")

# --- Behaviour ---
TIMEZONE = os.environ.get("SYNAPSE_TZ", "America/Chicago")
# Tuned on a 20-note corpus: 0.45 gives ~92% precision@3 with ~85% of notes getting
# at least one connection. Raise it for fewer, surer links; lower it for more.
AUTOLINK_THRESHOLD = float(os.environ.get("SYNAPSE_AUTOLINK", "0.45"))
DIGEST_DAY = int(os.environ.get("SYNAPSE_DIGEST_DAY", "6"))   # 0=Mon .. 6=Sun
DIGEST_HOUR = int(os.environ.get("SYNAPSE_DIGEST_HOUR", "9"))
RESURFACE_HOUR = int(os.environ.get("SYNAPSE_RESURFACE_HOUR", "8"))
ENABLE_SCHEDULER = _b("SYNAPSE_SCHEDULER", True)
# AuDHD-sensitive: streak + dropped-commitment digest. Default OFF for personal use.
GUILT_MECHANICS = _b("SYNAPSE_GUILT_MECHANICS", False)

MAX_UPLOAD_MB = int(os.environ.get("SYNAPSE_MAX_UPLOAD_MB", "25"))


def llm_ready() -> bool:
    return bool(ANTHROPIC_API_KEY)


def summary() -> dict:
    return {
        "app": APP_NAME,
        "base_url": BASE_URL,
        "db": str(DB_PATH),
        "telegram": bool(TELEGRAM_TOKEN),
        "llm": bool(ANTHROPIC_API_KEY),
        "model_smart": MODEL_SMART,
        "model_fast": MODEL_FAST,
        "embeddings": "voyage" if VOYAGE_API_KEY else ("openai" if OPENAI_API_KEY else "local"),
        "transcription": bool(OPENAI_API_KEY) and TRANSCRIBE != "off",
        "scheduler": ENABLE_SCHEDULER,
        "guilt_mechanics": GUILT_MECHANICS,
    }
