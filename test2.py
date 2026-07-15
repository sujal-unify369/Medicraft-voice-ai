import os
import io
import json
import asyncio
import logging
import traceback

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAI
from groq import Groq
from apps.prompts.prompt import SYSTEM_PROMPT

load_dotenv()

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("voice_pipeline")

# --- Fail fast if required env vars are missing ---
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
# Optional shared-secret for the websocket route. Set WS_AUTH_TOKEN in your
# .env if you want to require clients to pass ?token=... to connect.
WS_AUTH_TOKEN = os.getenv("WS_AUTH_TOKEN")

if not OPENROUTER_API_KEY:
    raise RuntimeError("OPENROUTER_API_KEY is not set - check your .env file")
if not GROQ_API_KEY:
    raise RuntimeError("GROQ_API_KEY is not set - check your .env file")

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Max audio chunk size: 10 MB (enforced in the receive loop below)
MAX_AUDIO_CHUNK_SIZE = 10 * 1024 * 1024

client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY,
)
groq_client = Groq(api_key=GROQ_API_KEY)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # Optional auth: reject the connection before accepting if a token is configured
    if WS_AUTH_TOKEN:
        token = websocket.query_params.get("token")
        if token != WS_AUTH_TOKEN:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()

    audio_bytes = b""  # Holds the current phrase's incoming mic audio

    try:
        while True:
            message = await websocket.receive()

            # 1. Capture incoming audio data (with a hard size cap)
            if "bytes" in message:
                audio_bytes += message["bytes"]
                if len(audio_bytes) > MAX_AUDIO_CHUNK_SIZE:
                    logger.warning("Audio chunk exceeded max size, dropping buffer")
                    await websocket.send_text(json.dumps({
                        "type": "error",
                        "text": "Audio chunk too large, discarded"
                    }))
                    audio_bytes = b""
                continue

            # 2. Triggered by the frontend once VAD detects end of speech
            if "text" not in message:
                continue

            data = json.loads(message["text"])
            if data.get("type") != "stop_and_process":
                continue

            if not audio_bytes:
                continue

            # Snapshot and reset the accumulator immediately so the next
            # phrase's audio can't get mixed into this turn's processing.
            current_audio = audio_bytes
            audio_bytes = b""

            # --- Step 1: Speech-to-text ---
            transcript = ""
            try:
                audio_file = ("live_audio.webm", io.BytesIO(current_audio))
                transcription = await asyncio.to_thread(
                    groq_client.audio.transcriptions.create,
                    file=audio_file,
                    model="whisper-large-v3",
                    response_format="json",
                    temperature=0.0,
                )
                transcript = (transcription.text or "").strip()
                await websocket.send_text(json.dumps({"type": "transcription", "text": transcript}))
            except Exception as e:
                logger.error("[Transcription error] %s", e)
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "Transcription failed"}))
                continue

            if not transcript:
                logger.info("Empty transcript, skipping LLM/TTS")
                continue

            # --- Step 2: LLM reply ---
            ai_text_reply = None
            try:
                ttt_response = await asyncio.to_thread(
                    groq_client.chat.completions.create,
                    model="llama-3.1-8b-instant",
                    temperature=0.4,
                    max_tokens=300,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": transcript},
                    ],
                )
                ai_text_reply = ttt_response.choices[0].message.content
                logger.info("LLM reply: %s", ai_text_reply)
                await websocket.send_text(json.dumps({"type": "response", "text": ai_text_reply}))
            except Exception as e:
                logger.error("[LLM error] %s", e)
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "AI text generation failed"}))
                continue

            if not ai_text_reply:
                logger.warning("AI did not generate a response; skipping TTS")
                continue

            # --- Step 3: Text-to-speech via OpenRouter ---
            try:
                tts = await asyncio.to_thread(
                    client.audio.speech.create,
                    model="hexgrad/kokoro-82m",
                    input=ai_text_reply,
                    voice="af_alloy",
                    response_format="mp3",
                )
                tts_audio_bytes = tts.read()
                await websocket.send_bytes(tts_audio_bytes)
            except Exception as e:
                logger.error("[TTS error] %s", e)
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "Audio generation failed"}))
                continue

    except WebSocketDisconnect:
        logger.info("Client disconnected.")