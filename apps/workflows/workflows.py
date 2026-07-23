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
from datetime import date

from fastapi import WebSocket

from apps.config import (
    STT_MODEL,
    TTT_MODEL,
    TTS_MODEL,
    SUMMARY_MODEL,
    EXTRACTION_MODEL,
    CHAT_THRESHOLD,
)
from apps.services.ai_clients import client, groq_client
from apps.services.database import add_data_to_db
from apps.helpers.helpers import safe_send_text, safe_send_bytes
from apps.prompts import SYSTEM_PROMPT, SUMMARY_PROMPT, EXTRACTION_PROMPT

logger = logging.getLogger("voice_pipeline")
date_today = date.today()


# ── Summary generation ──────────────────────────────────────────
async def generate_summary(old_messages: list):
    """Generate a concise summary of older conversation history."""
    formatted_prompt = SUMMARY_PROMPT.format(history=old_messages)
    summary = await asyncio.to_thread(
        client.chat.completions.create,
        model=SUMMARY_MODEL,
        temperature=0.6,
        max_tokens=300,
        messages=[{"role": "system", "content": formatted_prompt}],
    )
    return summary.choices[0].message.content


# ── Structured data extraction ──────────────────────────────────
async def extract_text(messages: list):
    """Extract structured payment commitment data from conversation."""
    formatted_prompt = EXTRACTION_PROMPT.format(
        current_date=date_today,
        history=messages,
    )
    res = await asyncio.to_thread(
        groq_client.chat.completions.create,
        model=EXTRACTION_MODEL,
        temperature=0.5,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": formatted_prompt}],
    )
    return res.choices[0].message.content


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
    CancelledError at the next await point (each asyncio.to_thread call is a
    cancellation point).
    """
    try:
        # --- Step 1: Speech-to-text ---
        audio_file = ("live_audio.webm", io.BytesIO(current_audio))
        size_in_kb = len(current_audio) / 1024
        print(f"Audio chunk size: {size_in_kb:.2f} KB")

        transcription = await asyncio.to_thread(
            groq_client.audio.transcriptions.create,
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

        # --- Step 2: LLM response ---

        # ---- History control and cache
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

        # if history is long and no summary is currently in flight, kick one off
        if len(history) >= (2 * CHAT_THRESHOLD) and cache.get("summary_task") is None:
            cache["summary_span"] = 2 * CHAT_THRESHOLD
            cache["summary_task"] = asyncio.create_task(
                generate_summary(history[:2 * CHAT_THRESHOLD])
            )
            result = asyncio.create_task(extract_text(history))

        completion = await asyncio.to_thread(
            client.chat.completions.create,
            model=TTT_MODEL,
            messages=[{"role": "system", "content": SYSTEM_PROMPT}, *history],
        )
        ai_text_reply = (completion.choices[0].message.content or "").strip()

        if not ai_text_reply:
            logger.warning("AI did not generate a response; skipping TTS")
            return

        history.append({"role": "assistant", "content": ai_text_reply})
        asyncio.create_task(add_data_to_db("1", history[-2:]))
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
            await safe_send_text(websocket, json.dumps({"type": "audio_meta", "turn_id": turn_id}))
            await safe_send_bytes(websocket, audio_bytes_out)
        except Exception as e:
            logger.error("[TTS error] %s", e)
            traceback.print_exc()
            await safe_send_text(
                websocket, json.dumps({"type": "error", "text": "Audio generation failed"})
            )

    except asyncio.CancelledError:
        logger.info("Turn %s cancelled (barge-in)", turn_id)
        raise

    except Exception as e:
        logger.error("[Turn error] %s", e)
        traceback.print_exc()
        await safe_send_text(websocket, json.dumps({"type": "error", "text": "Processing failed"}))
