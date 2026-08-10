"""
Voice-AI pipeline workflows.

Contains the core STT → LLM → TTS orchestration logic including
summary generation, structured data extraction, and the full
turn-processing pipeline.
"""
import json
import asyncio
import logging
import traceback
import re

from fastapi import WebSocket

from apps.config import (
    TTS_MODEL,
)
from apps.services import STT
from apps.helpers.llm_helper import HistoryManager
from apps.services import TTS
from apps.services import LLM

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
    from apps.helpers import send_text
    """
    Runs STT -> LLM -> TTS for a single user turn as a cancellable background
    task. If the client sends an "interrupt" for this turn_id, the endpoint
    calls .cancel() on the asyncio.Task wrapping this coroutine, which raises
    CancelledError at the next await point.

    send_lock is shared across the whole connection (main loop + this task +
    the tts_pipeline task) so websocket sends never interleave/race, which
    was previously causing intermittent send errors that killed the session.
    """ 
    tts_task: asyncio.Task | None = None
    user_turn_index: int | None = None
    stt = STT() 
    llm = LLM()
    tts = TTS()  


    try:
        transcript = await stt.stt_pipeline(current_audio,turn_state,send_lock,websocket,turn_id)

        # Validate transcript before proceeding
        if not transcript:
            logger.warning("Empty transcript received; skipping LLM/TTS for turn %s", turn_id)
            return

        # ---- History control and cache
        history.append({"role": "user", "content": transcript})
        user_turn_index = len(history) - 1  # so we can roll this back on cancel
        # control conversation cache and history
        conversation = HistoryManager()
        conversation.process_cache(cache, history)

        # --- Step 2: LLM response, streamed straight into TTS ---
        logger.info("Generating Response(TTT)")
        # here is ttt -> ttt
        tts_queue: asyncio.Queue = asyncio.Queue()
        logger.info("Entering into TTS pipeline")
        tts_task = asyncio.create_task(
            tts.tts_pipeline(tts_queue, websocket, turn_id,TTS_MODEL, send_lock,turn_state)
        )

        ai_text_reply = ""
        buffer = ""
        first_chunk_sent = False

        async for chunk in llm.llm_stream(history):
            delta = chunk.choices[0].delta.content or ""
            if not delta:
                continue

            ai_text_reply += delta
            buffer += delta
            await send_text(json.dumps({"type": "response_chunk", "text": delta}),turn_state,send_lock,websocket,turn_id)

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
            await send_text(json.dumps({"type": "error", "text": "Processing failed"}),turn_state,send_lock,websocket,turn_id)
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