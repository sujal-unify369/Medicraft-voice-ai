import os
import io
import json
import logging
import traceback

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query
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

# Max audio chunk size: 10 MB (now actually enforced below)
MAX_AUDIO_CHUNK_SIZE = 10 * 1024 * 1024

client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY,
)
groq_client = Groq(api_key=GROQ_API_KEY)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str | None = Query(default=None)):
    # --- Optional auth gate: reject before accept() if a token is configured ---
    if WS_AUTH_TOKEN and token != WS_AUTH_TOKEN:
        await websocket.close(code=4401)  # custom "unauthorized" close code
        return

    await websocket.accept()
    try:
        while True:
            # 1. Catch the audio sent from the browser
            #
            # IMPORTANT ASSUMPTION: this code treats each received message as
            # ONE COMPLETE, independently-decodable audio file (e.g. a full
            # recording, or a MediaRecorder blob captured with `stop()` rather
            # than periodic `timeslice` chunks). If your frontend streams
            # periodic MediaRecorder `ondataavailable` chunks on an interval,
            # only the FIRST chunk contains valid container headers and later
            # chunks will fail or produce garbage transcriptions. If that's
            # your setup, buffer/concatenate all chunks for a session (or use
            # a proper streaming STT flow) before calling the transcription
            # API, rather than transcribing each raw chunk in isolation.
            audio_chunk = await websocket.receive_bytes()

            # --- Enforce the size limit we declare ---
            if len(audio_chunk) > MAX_AUDIO_CHUNK_SIZE:
                logger.warning("Rejected audio chunk of %d bytes (limit %d)", len(audio_chunk), MAX_AUDIO_CHUNK_SIZE)
                await websocket.send_text(json.dumps({"type": "error", "text": "Audio chunk exceeds max size"}))
                continue

            if not audio_chunk:
                await websocket.send_text(json.dumps({"type": "error", "text": "Empty audio chunk"}))
                continue

            # --- Step 1: Transcribe audio via Groq Whisper ---
            try:
                audio_file = ("live_audio.webm", io.BytesIO(audio_chunk))
                transcription = groq_client.audio.transcriptions.create(
                    file=audio_file,
                    model="whisper-large-v3",
                    response_format="json",
                    temperature=0.0,
                )
                transcript = (transcription.text or "").strip()
                logger.info("Transcript: %s", transcript)

                if not transcript:
                    # Nothing useful was said (silence/noise) - skip the LLM/TTS
                    # steps instead of burning API calls on empty input.
                    await websocket.send_text(json.dumps({"type": "transcription", "text": ""}))
                    continue

                await websocket.send_text(json.dumps({"type": "transcription", "text": transcript}))
            except Exception as e:
                logger.error("[Transcription error] %s", e)
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "Transcription failed"}))
                continue

            # --- Step 2: Generate text reply via Groq LLM ---
            ai_text_reply = None
            try:
                ttt_response = groq_client.chat.completions.create(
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

            # --- Step 3: Generate TTS audio via OpenRouter ---
            if not ai_text_reply:
                logger.warning("AI did not generate a response; skipping TTS")
                continue

            try:
                tts = client.audio.speech.create(
                    model="hexgrad/kokoro-82m",
                    input=ai_text_reply,
                    voice="af_alloy",
                    response_format="mp3",
                )
                audio_bytes = tts.read()
                await websocket.send_bytes(audio_bytes)
            except Exception as e:
                logger.error("[TTS error] %s", e)
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "Audio generation failed"}))
                continue

    except WebSocketDisconnect:
        logger.info("User disconnected gracefully.")
    except Exception as e:
        logger.error("Error in loop: %s", e)
        traceback.print_exc()
        try:
            await websocket.close(code=1011)  # internal error
        except Exception:
            pass