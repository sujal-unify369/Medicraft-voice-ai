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
from apps.services import client, groq_client, voice_client,elevenlabs_client
from apps.infrastructure import add_data_to_db
from apps.helpers import safe_send_text, generate_summary, extract_text, pcm_to_wav_bytes, tts_pipeline
from apps.prompts import SYSTEM_PROMPT

logger = logging.getLogger("voice_pipeline-workflow.py")

SENTENCE_END_RE = re.compile(r"[.!?]+[\s\n]|\n+")
FIRST_CHUNK_RE = re.compile(r"[.!?,]+[\s\n]|\n+")

# Waiting for punctuation before the very first TTS chunk can cost several
# hundred ms if the model's opening clause is long (e.g. "Hi John, thanks
# for calling in today regarding your CPAP balance,..."). For the first
# chunk only, we also cut on a word-count fallback so audio starts as soon
# as there's enough text to sound natural, regardless of punctuation.
FIRST_CHUNK_MIN_WORDS = 2


# ── Full turn pipeline: STT → LLM → TTS ────────────────────────
async def process_turn(
    websocket: WebSocket,
    current_audio: bytes,
    turn_id: int,
    history: list,
    cache: dict,
    send_lock: asyncio.Lock,
    turn_state
):
    """
    Runs STT -> LLM -> TTS for a single user turn as a cancellable background
    task. If the client sends an "interrupt" for this turn_id, the endpoint
    calls .cancel() on the asyncio.Task wrapping this coroutine, which raises
    CancelledError at the next await point.

    send_lock is shared across the whole connection (main loop + this task +
    the tts_pipeline task) so websocket sends never interleave/race, which
    was previously causing intermittent send errors that killed the session.
    """

    async def send_text(payload: str):
        if turn_state["active_turn_id"] != turn_id:
            return  # this turn is stale — don't even bother sending
        async with send_lock:
            await safe_send_text(websocket, payload)

    tts_task: asyncio.Task | None = None
    user_turn_index: int | None = None

    try:
        # --- Step 1: Speech-to-text ---
        
        wav_bytes = pcm_to_wav_bytes(current_audio, sample_rate=16000)
        audio_file = ("live_audio.wav", io.BytesIO(wav_bytes))

        size_in_kb = len(wav_bytes) / 1024
        logger.info(f"Audio chunk size: {size_in_kb:.2f} KB")
        logger.info("Generating trascripsion")
        transcription = await groq_client.audio.transcriptions.create(
            file=audio_file,
            model=STT_MODEL,
            response_format="json",
            temperature=0.0,
        )
        transcript = (transcription.text or "").strip()
        await send_text(json.dumps({"type": "transcription", "text": transcript}))

        if not transcript:
            logger.warning("Empty transcript; skipping LLM/TTS for turn %s", turn_id)
            return

        # ---- History control and cache
        history.append({"role": "user", "content": transcript})
        user_turn_index = len(history) - 1  # so we can roll this back on cancel

        # if a background summary finished since last turn, consume it now
        if cache.get("summary_task") is not None and cache["summary_task"].done():
            try:
                summary_text = cache["summary_task"].result()
                cache["summary"] = summary_text
                del history[:cache["summary_span"]]
                history.insert(0, {"role": "system", "content": summary_text})
                user_turn_index = len(history) - 1  # index shifted after the splice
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
            # keep a reference so it isn't garbage-collected mid-flight
            cache["extract_task"] = asyncio.create_task(extract_text(history))

        # --- Step 2: LLM response, streamed straight into TTS ---
        logger.info("Generating Response(TTT)")
        llm_stream = await groq_client.chat.completions.create(
            model=TTT_MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, *history],
            stream=True,
        )
        tts_queue: asyncio.Queue = asyncio.Queue()
        logger.info("Entering into TTS pipeline")
        tts_task = asyncio.create_task(
            tts_pipeline(tts_queue, websocket, turn_id, voice_client, TTS_MODEL, send_lock,turn_state)
        )

        ai_text_reply = ""
        buffer = ""
        first_chunk_sent = False

        async for chunk in llm_stream:
            delta = chunk.choices[0].delta.content or ""
            if not delta:
                continue

            ai_text_reply += delta
            buffer += delta
            await send_text(json.dumps({"type": "response_chunk", "text": delta}))

            while True:
                pattern = FIRST_CHUNK_RE if not first_chunk_sent else SENTENCE_END_RE
                match = pattern.search(buffer)

                if match:
                    boundary = match.end()
                    sentence, buffer = buffer[:boundary].strip(), buffer[boundary:]
                    if sentence:
                        await tts_queue.put(sentence)
                        first_chunk_sent = True
                    # NOTE: no mid-loop flush of leftover buffer here — that
                    # was the bug causing duplicated/overlapping TTS
                    # fragments. The remainder (for later chunks) is only
                    # flushed once, after the stream ends.
                    continue

                # No punctuation yet. For the first chunk only, don't keep
                # waiting on it — if we already have a few words, ship them
                # so audio starts immediately instead of stalling on the
                # model's first clause.
                if not first_chunk_sent and len(buffer.split()) >= FIRST_CHUNK_MIN_WORDS:
                    sentence, buffer = buffer.strip(), ""
                    if sentence:
                        await tts_queue.put(sentence)
                        first_chunk_sent = True
                    continue

                break

        # LLM stream is fully done — flush whatever partial text never
        # ended on punctuation.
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
        logger.info("workflow ended succesfully.")

    except asyncio.CancelledError:
        logger.info("Turn %s cancelled (barge-in)", turn_id)
        # Roll back the dangling user turn (no assistant reply was appended
        # for it) so the next turn's history starts clean instead of having
        # two "user" messages back to back.
        if user_turn_index is not None and len(history) > user_turn_index \
                and history[user_turn_index].get("role") == "user":
            del history[user_turn_index:]
        raise
    except Exception as e:
        logger.error("[Turn error] %s", e)
        traceback.print_exc()
        try:
            await send_text(json.dumps({"type": "error", "text": "Processing failed"}))
        except Exception:
            logger.exception("Failed to notify client of turn error")
    finally:
        if tts_task is not None and not tts_task.done():
            tts_task.cancel()
        if tts_task is not None:
            try:
                await asyncio.wait_for(asyncio.gather(tts_task, return_exceptions=True), timeout=5.0)
            except asyncio.TimeoutError:
                logger.error("tts_task for turn %s did not finish cancelling within 5s — abandoning", turn_id)