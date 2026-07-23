"""
AI client singletons for the Voice-AI pipeline.

Both clients are initialised once at import time and can be
imported by any module that needs to call STT, LLM, or TTS APIs.
"""

from openai import OpenAI
from groq import Groq
from apps.config import OPENROUTER_API_KEY, GROQ_API_KEY

# ── OpenRouter (OpenAI-compatible) client ───────────────────────
client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY,
)

# ── Groq client (used for STT & extraction) ────────────────────
groq_client = Groq(api_key=GROQ_API_KEY)
