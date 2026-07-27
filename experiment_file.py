from httpcore import stream
from sqlalchemy.sql.functions import current_date
import os
import io
import json
import asyncio
import logging
import traceback
import re

from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, status
from fastapi.middleware.cors import CORSMiddleware
from starlette.websockets import WebSocketState
from openai import AsyncOpenAI
from groq import AsyncGroq
from apps.prompts import SYSTEM_PROMPT,SUMMARY_PROMPT,EXTRACTION_PROMPT
from sqlalchemy import create_engine, text 
from datetime import date

load_dotenv() 

#CHAT THRESHHOLD 
chat_threshold = int(os.getenv('CHAT_THRESHOLD'))
date_today = date.today()

# -- logging basic config 
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("voice_pipeline")

#database config 
DATABASE_URL = os.getenv("POSTGRE_URL") 
# 2. Connect to the database
engine = create_engine(DATABASE_URL)

# --- Fail fast if required env vars are missing ---
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
# Optional shared-secret for the websocket route. Set WS_AUTH_TOKEN in your
# .env if you want to require clients to pass ?token=... to connect.
WS_AUTH_TOKEN = os.getenv("WS_AUTH_TOKEN")

# ALL MODELS
STT_MODEL = os.getenv("STT_MODEL")
TTT_MODEL = os.getenv("TTT_MODEL")  
TTS_MODEL = os.getenv("TTS_MODEL")
SUMMARY_MODEL = os.getenv("SUMMARY_MODEL")  
EXTRACTION_MODEL = os.getenv("EXTRACTION_MODEL") 

if not OPENROUTER_API_KEY:
    raise RuntimeError("OPENROUTER_API_KEY is not set - check your .env file")
if not GROQ_API_KEY:
    raise RuntimeError("GROQ_API_KEY is not set - check your .env file")

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allows all origins
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Max audio chunk size: 10 MB (enforced in the receive loop below)
MAX_AUDIO_CHUNK_SIZE = 10 * 1024 * 1024

client = AsyncOpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=OPENROUTER_API_KEY,
)
groq_client = AsyncGroq(api_key=GROQ_API_KEY)


# it is for sending the ai response and transcription to the frontend to prevent crash
async def safe_send_text(websocket: WebSocket, payload: str):
    """Send text only if the socket is still actually connected. Prevents
    the 'websocket.send after close' crash when a background task finishes
    processing after the client has already disconnected or the socket
    closed for some other reason."""
    if websocket.client_state != WebSocketState.CONNECTED:
        return
    try:
        await websocket.send_text(payload)
    except Exception:
        logger.debug("send_text failed; socket likely closed mid-send")

# send the audio bytes and to prevent crash
async def safe_send_bytes(websocket: WebSocket, payload: bytes):
    if websocket.client_state != WebSocketState.CONNECTED:
        return
    try:
        await websocket.send_bytes(payload)
    except Exception:
        logger.debug("send_bytes failed; socket likely closed mid-send") 

# generate the summary of old messages 
async def generate_summary(old_messages: list):
    formatted_prompt = SUMMARY_PROMPT.format(history=old_messages)
    summary = await asyncio.to_thread(
        client.chat.completions.create,
        model=SUMMARY_MODEL,
        temperature=0.6,
        max_tokens=300,
        messages=[{"role": "system", "content": formatted_prompt}],
    )
    return summary.choices[0].message.content 

# IMPORTANT THING EXTRACKER 
async def extract_text(messages: list): 
    formatted_prompt = EXTRACTION_PROMPT.format(
        current_date = date_today, 
        history= messages
    )
    res = await asyncio.to_thread(
        groq_client.chat.completions.create(
            model=EXTRACTION_MODEL,
            temperature=0.5, 
            response_format= {
                type: "json_schema"
            },
            messages=[{"role":"system","content":formatted_prompt}]
        )
    )
    return res.choices[0].message.content

# store data in database
def _save_transcripts_blocking(session_id: str, transcriptions_list: list):
    with engine.connect() as conn:
        query = text("""
            INSERT INTO voice_sessions (session_id, session_data)
            VALUES (
                :session_id, 
                jsonb_build_object(
                    'transcriptions', CAST(:transcriptions AS jsonb)
                )
            )
            ON CONFLICT (session_id) 
            DO UPDATE SET session_data = jsonb_set(
                voice_sessions.session_data, 
                '{transcriptions}', 
                (voice_sessions.session_data->'transcriptions') || CAST(:transcriptions AS jsonb)
            );
        """)

        conn.execute(query, {
            "session_id": session_id,
            "transcriptions": json.dumps(transcriptions_list)
        })
        conn.commit()
async def add_data_to_db(session_id: str, transcriptions_list: list): 
    # Offload the blocking DB call to a separate thread!
    # This returns instantly to the event loop, keeping audio perfectly smooth.
    await asyncio.to_thread(_save_transcripts_blocking, session_id, transcriptions_list) 


# to stream ttt feed sentence directly into tts 
async def token_to_sentence_stream(llm_stream):
    """
    Accepts streamed LLM tokens and yields full sentences
    as soon as sentence boundary punctuation is detected.
    """
    buffer = ""
    sentence_pattern = re.compile(r'([.!?])(?:\s+|$)')

    async for chunk in llm_stream:
        token = chunk.choices[0].delta.content or ""
        buffer += token

        while True:
            match = sentence_pattern.search(buffer)
            if not match:
                break
            split_pos = match.end()
            sentence = buffer[:split_pos].strip()
            buffer = buffer[split_pos:]
            if sentence:
                yield sentence

    if buffer.strip():
        yield buffer.strip()


async def process_turn(websocket: WebSocket, current_audio: bytes, turn_id: int, history: list,cache : dict):
    """
    Runs STT -> LLM -> TTS for a single user turn as a cancellable background
    task. If the client sends an "interrupt" for this turn_id, the endpoint
    calls .cancel() on the asyncio.Task wrapping this coroutine, which raises
    CancelledError at the next await point (each asyncio.to_thread call is a
    cancellation point).
    """
    try:
        # --- Step 1: Speech-to-text ---
        audio_file = ("live_audio.webm", io.BytesIO(current_audio)) # weak point can use reddis
        # len(current_audio) gives size in bytes. Divide by 1024 for KB.
        size_in_kb = len(current_audio) / 1024

        print(f"Audio chunk size: {size_in_kb:.2f} KB")
        
        """
         to_thread = Go sit in the corner, take all the time and internet 
         bandwidth you need to talk to the server, and let me know when 
         you're done. In the meantime, I've got more live audio to capture,
         and I can't afford to freeze
         """
        transcription = await groq_client.audio.transcriptions.create(
            file=audio_file,
            model=STT_MODEL,
            response_format="json",
            temperature=0.0,
        )
        transcript = (transcription.text or "").strip()
        print("trascripsion  : -> ",transcript)
        transcript = (transcription.text or "").strip()
        await safe_send_text(websocket, json.dumps({"type": "transcription", "text": transcript}))

        if not transcript:
            logger.warning("Empty transcript; skipping LLM/TTS for turn %s", turn_id)
            return

        # --- Step 2: LLM response ---
        
        # ----History control and cache..
        history.append({"role": "user", "content": transcript})

        # if a background summary finished since last turn, consume it now
        if cache.get("summary_task") is not None and cache["summary_task"].done():
            try:
                summary_text = cache["summary_task"].result()
                cache["summary"] = summary_text
                del history[:cache["summary_span"]]
                history.insert(0, {"role": "system", "content": summary_text})
                # persist to DB here
            except Exception:
                logger.exception("Background summary generation failed; discarding")
            finally:
                cache["summary_task"] = None

        # if history is long and no summary is currently in flight, kick one off in background
        if len(history) >= (2 * chat_threshold) and cache.get("summary_task") is None:
            cache["summary_span"] = 2 * chat_threshold
            cache["summary_task"] = asyncio.create_task(generate_summary(history[:2 * chat_threshold])) 
            result = asyncio.create_task(extract_text(history))
        completion = await asyncio.to_thread(
            client.chat.completions.create,
            model=TTT_MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, *history],
            stream=True
        )
        ai_text_reply = (completion.choices[0].message.content or "").strip()

        if not ai_text_reply:
            logger.warning("AI did not generate a response; skipping TTS")
            return

        history.append({"role": "assistant", "content": ai_text_reply})  
        asyncio.create_task(add_data_to_db("1",history[-2:]))
        await safe_send_text(websocket, json.dumps({"type": "response", "text": ai_text_reply}))

        # --- Step 3: Text-to-speech ---
        try:
            tts = await asyncio.to_thread(
                client.audio.speech.create,
                model=TTS_MODEL,
                input=ai_text_reply,
                voice="af_alloy",
                response_format="mp3",
            )
            audio_bytes_out = tts.read()

            # Tell the frontend which turn this audio belongs to, so it can
            # drop it if the turn was interrupted in the meantime.
            """
            [Backend] ---> sends {"type": "audio_meta", "turn_id": 42} ---> [Frontend]
            [Backend] ---> sends Audio Chunk (Turn 42) ------------------> [Frontend] (Plays it ✓)
            *User Interrupts! Turn changes to 43*
            [Backend] ---> sends Audio Chunk (Old Turn 42 caught in network) -> [Frontend] (Checks ID... "Wait, we are on Turn 43 now! Toss this in the trash!") ✗
            """
            await safe_send_text(websocket, json.dumps({"type": "audio_meta", "turn_id": turn_id}))
            await safe_send_bytes(websocket, audio_bytes_out)
        except Exception as e:
            logger.error("[TTS error] %s", e)
            traceback.print_exc()
            await safe_send_text(websocket, json.dumps({"type": "error", "text": "Audio generation failed"}))

    except asyncio.CancelledError:
        # Expected path when the user barges in. Note: if cancellation lands
        # right after we appended the user turn but before the assistant
        # reply, history will contain a dangling user message with no
        # assistant reply yet — that's fine, the next turn's user message
        # will simply follow it (some models handle back-to-back user turns
        # fine; if yours doesn't, pop the last entry here before re-raising).
        logger.info("Turn %s cancelled (barge-in)", turn_id)
        raise

    except Exception as e:
        logger.error("[Turn error] %s", e)
        traceback.print_exc()
        await safe_send_text(websocket, json.dumps({"type": "error", "text": "Processing failed"}))


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # Optional auth: reject the connection before accepting if a token is configured
    if WS_AUTH_TOKEN:
        token = websocket.query_params.get("token")
        if token != WS_AUTH_TOKEN:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()

    audio_bytes = b""       # Holds the current phrase's incoming mic audio
    conversation_history = []  # [{"role": "user"/"assistant", "content": ...}, ...] 
    cache = {"summary":"None"} # for the efficiency...

    current_task: asyncio.Task | None = None
    current_turn_id: int | None = None

    try:
        while True:
            try:
                message = await websocket.receive()
            except RuntimeError:
                # Starlette raises this instead of WebSocketDisconnect if the
                # disconnect was already inferred (e.g. a concurrent send in
                # process_turn failed first because the client vanished).
                # Treat it the same as a disconnect.
                logger.info("Client disconnected (detected via failed receive).")
                break

            # 1. Capture incoming audio data (with a hard size cap)
            # "bytes": b"\x00\x01\x10\x11..." # <-- This is the actual raw 0s and 1s!
            if "bytes" in message:
                audio_bytes += message["bytes"]
                if len(audio_bytes) > MAX_AUDIO_CHUNK_SIZE:
                    logger.warning("Audio chunk exceeded max size, dropping buffer")
                    await safe_send_text(websocket, json.dumps({
                        "type": "error",
                        "text": "Audio chunk too large, discarded"
                    }))
                    audio_bytes = b""
                continue

            # 2. Control messages from the frontend
            if "text" not in message:
                continue

            data = json.loads(message["text"])
            msg_type = data.get("type")

            # --- Barge-in: client detected the user speaking over the AI ---
            if msg_type == "interrupt":
                interrupt_turn_id = data.get("turn_id")
                if (
                    current_task is not None
                    and not current_task.done()
                    and interrupt_turn_id == current_turn_id
                ):
                    current_task.cancel()
                    logger.info("Cancelled turn %s due to barge-in", interrupt_turn_id)
                await safe_send_text(websocket, json.dumps({
                    "type": "interrupted",
                    "turn_id": interrupt_turn_id
                }))
                continue

            # --- New user utterance ready to process ---
            if msg_type == "stop_and_process":
                if not audio_bytes:
                    continue

                # Snapshot and reset the accumulator immediately so the next
                # phrase's audio can't get mixed into this turn's processing.
                current_audio = audio_bytes
                audio_bytes = b""

                turn_id = data.get("turn_id")

                # Safety net: if a previous turn's task is somehow still
                # running (client should normally send "interrupt" first),
                # cancel it before starting the new one.
                if current_task is not None and not current_task.done():
                    current_task.cancel()

                current_turn_id = turn_id
                current_task = asyncio.create_task(
                    process_turn(websocket, current_audio, turn_id, conversation_history,cache)
                )
                continue

    except WebSocketDisconnect:
        logger.info("Client disconnected.")

    finally:
        # Always make sure we don't leave a background task running (and
        # trying to send on a dead socket) after the connection ends, no
        # matter which path got us here.
        if current_task is not None and not current_task.done():
            current_task.cancel()