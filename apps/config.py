"""
Centralized configuration for the Voice-AI application.

All environment variables, constants, and fail-fast validation
are consolidated here so every other module can simply import
what it needs without touching os.getenv() directly.
"""

import os
from dotenv import load_dotenv

load_dotenv()

# ── Chat threshold ──────────────────────────────────────────────
CHAT_THRESHOLD = int(os.getenv("CHAT_THRESHOLD", "6"))

# ── Database ────────────────────────────────────────────────────
DATABASE_URL = os.getenv("POSTGRE_URL")

# ── API Keys ────────────────────────────────────────────────────
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY")

# Optional shared-secret for the websocket route.
# Set WS_AUTH_TOKEN in your .env if you want to require clients
# to pass ?token=... to connect.
WS_AUTH_TOKEN = os.getenv("WS_AUTH_TOKEN")

# ── Model names ─────────────────────────────────────────────────
STT_MODEL = os.getenv("STT_MODEL")
TTT_MODEL = os.getenv("TTT_MODEL")
TTS_MODEL = os.getenv("TTS_MODEL")
SUMMARY_MODEL = os.getenv("SUMMARY_MODEL")
EXTRACTION_MODEL = os.getenv("EXTRACTION_MODEL") 
TELNYX_API_KEY = os.getenv("TELNYX_API_KEY")

# ── Constants ───────────────────────────────────────────────────
# Max audio chunk size: 10 MB (enforced in the receive loop)
MAX_AUDIO_CHUNK_SIZE = 10 * 1024 * 1024

# ── Fail-fast validation ────────────────────────────────────────
if not OPENROUTER_API_KEY:
    raise RuntimeError("OPENROUTER_API_KEY is not set - check your .env file")
if not GROQ_API_KEY:
    raise RuntimeError("GROQ_API_KEY is not set - check your .env file")
