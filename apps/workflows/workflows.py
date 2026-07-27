"""
Voice-AI pipeline workflows.

Contains the core STT → LLM → TTS orchestration logic including
summary generation, structured data extraction, and the full
turn-processing pipeline.
"""

import io
import json
import asyncio
import logging
import traceback
import re

from fastapi import WebSocket

from apps.config import (
    STT_MODEL,
    TTT_MODEL,
    TTS_MODEL,
)
from apps.services import client, groq_client
from apps.infrastructure import add_data_to_db
from apps.helpers import safe_send_text, generate_summary, extract_text, pcm_to_wav_bytes, tts_pipeline
from apps.prompts import SYSTEM_PROMPT

logger = logging.getLogger("voice_pipeline")
SENTENCE_END_RE = re.compile(r"[.!?]+[\s\n]|\n+")
FIRST_CHUNK_RE = re.compile(r"[.!?,]+[\s\n]|\n+")

# ── Full turn pipeline: STT → LLM → TTS ────────────────────────
async def process_turn(
    websocket: WebSocket,
    current_audio: bytes,
    turn_id: int,
    history: list,
    cache: dict,
):
    """
    Runs STT -> LLM -> TTS for a single user turn as a cancellable background
    task. If the client sends an "interrupt" for this turn_id, the endpoint
    calls .cancel() on the asyncio.Task wrapping this coroutine, which raises
    CancelledError at the next await point.
    """
    try:
        # --- Step 1: Speech-to-text ---
        wav_bytes = pcm_to_wav_bytes(current_audio, sample_rate=16000) 

        # TEMP DEBUG — remove after diagnosing
        with open(f"debug_turn_{turn_id}.wav", "wb") as f:
            f.write(wav_bytes)
        audio_file = ("live_audio.wav", io.BytesIO(wav_bytes))

        size_in_kb = len(wav_bytes) / 1024
        print(f"Audio chunk size: {size_in_kb:.2f} KB")

        transcription = await groq_client.audio.transcriptions.create(
            file=audio_file,
            model=STT_MODEL,
            response_format="json",
            temperature=0.0,
        )
        transcript = (transcription.text or "").strip()
        await safe_send_text(websocket, json.dumps({"type": "transcription", "text": transcript})) 

        if not transcript:
            logger.warning("Empty transcript; skipping LLM/TTS for turn %s", turn_id)
            return

        # ---- History control and cache
        history.append({"role": "user", "content": transcript})

        # if a background summary finished since last turn, consume it now
        if cache.get("summary_task") is not None and cache["summary_task"].done():
            try:
                summary_text = cache["summary_task"].result()
                cache["summary"] = summary_text
                del history[:cache["summary_span"]]
                history.insert(0, {"role": "system", "content": summary_text})
            except Exception:
                logger.exception("Background summary generation failed; discarding")
            finally:
                cache["summary_task"] = None

        # if history is long and no summary is currently in flight, kick one off
        from apps.config import CHAT_THRESHOLD
        if len(history) >= (2 * CHAT_THRESHOLD) and cache.get("summary_task") is None:
            cache["summary_span"] = 2 * CHAT_THRESHOLD
            cache["summary_task"] = asyncio.create_task(
                generate_summary(history[:2 * CHAT_THRESHOLD])
            )
            result = asyncio.create_task(extract_text(history))

        # --- Step 2: LLM response, streamed straight into TTS ---
        llm_stream = await client.chat.completions.create(
            model=TTT_MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, *history],
            stream=True,
        )
        tts_queue: asyncio.Queue = asyncio.Queue()
        tts_task = asyncio.create_task(
            tts_pipeline(tts_queue, websocket, turn_id, client, TTS_MODEL)
        )

        ai_text_reply = ""
        buffer = ""
        first_chunk_sent = False   # <-- moved here, persists across the whole stream

        async for chunk in llm_stream:
            delta = chunk.choices[0].delta.content or ""
            if not delta:
                continue

            ai_text_reply += delta
            buffer += delta

            await safe_send_text(
                websocket, json.dumps({"type": "response_chunk", "text": delta})
            )

            while True:
                pattern = FIRST_CHUNK_RE if not first_chunk_sent else SENTENCE_END_RE
                match = pattern.search(buffer)
                if not match:
                    break
                boundary = match.end()
                sentence, buffer = buffer[:boundary].strip(), buffer[boundary:]
                if sentence:
                    await tts_queue.put(sentence)
                    first_chunk_sent = True
                # flush whatever's left (LLM may not end on punctuation)
                if buffer.strip():
                    await tts_queue.put(buffer.strip())

        # signal worker to stop, then wait for all queued audio to finish sending
        await tts_queue.put(None)
        await tts_task

        ai_text_reply = ai_text_reply.strip()
        if not ai_text_reply:
            logger.warning("AI did not generate a response; skipping history append")
            return

        history.append({"role": "assistant", "content": ai_text_reply})
    except asyncio.CancelledError:
        logger.info("Turn %s cancelled (barge-in)", turn_id)
        raise
    except Exception as e:
        logger.error("[Turn error] %s", e)
        traceback.print_exc()
        await safe_send_text(websocket, json.dumps({"type": "error", "text": "Processing failed"}))
