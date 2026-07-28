"""
AI client singletons for the Voice-AI pipeline (async version).

Both clients are initialised once at import time and can be
imported by any module that needs to call STT, LLM, or TTS APIs.
"""

from openai import AsyncOpenAI
from groq import AsyncGroq
from elevenlabs.client import ElevenLabs
from apps.config import OPENROUTER_API_KEY, GROQ_API_KEY, ELEVENLABS_API_KEY

# ── OpenRouter (OpenAI-compatible) client ───────────────────────
client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY,
)

voice_client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY
)
# ── Groq client (used for STT & extraction) ────────────────────
groq_client = AsyncGroq(api_key=GROQ_API_KEY)

# testing elevenlabs 
elevenlabs_client = ElevenLabs(
    api_key=ELEVENLABS_API_KEY,
)
