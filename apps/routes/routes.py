"""
WebSocket and HTTP routing for the Voice-AI application.

Handles VAD and barge-in completely on the server side.
"""

import json
import logging
import asyncio
import time
import os

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from fastapi.responses import HTMLResponse

from apps.config import WS_AUTH_TOKEN
from apps.helpers import safe_send_text,VADSession,resample_48k_to_16k
from apps.workflows import process_turn

logger = logging.getLogger("voice_pipeline")
router = APIRouter(tags=["Voice AI"])


@router.get("/", response_class=HTMLResponse)
async def get_index():
    filepath = os.path.join(os.path.dirname(__file__), "..", "frontend", "only_audio.html")
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    except FileNotFoundError:
        return HTMLResponse(content="<h3>only_audio.html not found</h3>", status_code=404)


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if WS_AUTH_TOKEN and WS_AUTH_TOKEN.strip():
        token = websocket.query_params.get("token")
        if token != WS_AUTH_TOKEN:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()

    vad_session = VADSession(sample_rate=16000)
    conversation_history = []
    cache = {"summary": "None"}

    # Single lock shared by EVERY sender on this connection (main loop,
    # process_turn, tts_pipeline) so sends never interleave/race.
    send_lock = asyncio.Lock()

    current_task: asyncio.Task | None = None
    current_turn_id: int = 0

    SILENCE_THRESHOLD_SEC = 0.7
    MAX_UTTERANCE_SEC = 20.0
    last_speech_timestamp = None
    speech_started_at = None
    has_active_speech = False

    async def locked_send_text(payload: str):
        async with send_lock:
            await safe_send_text(websocket, payload)

    async def cancel_current_turn(reason: str):
        """Mark the turn dead and notify the client IMMEDIATELY, then hand off
        teardown to a background task so the main receive loop is NEVER blocked
        waiting on it. The loop must always be free to listen for the next chunk."""
        nonlocal current_task
        if current_task is None or current_task.done():
            return

        task_to_cancel = current_task
        current_task = None                     # free the slot right away
        # turn_state["active_turn_id"] = -1       # any in-flight sender now drops its chunks

        try:
            await locked_send_text(json.dumps({"type": "interrupted", "turn_id": current_turn_id, "reason": reason}))
            await locked_send_text(json.dumps({"type": "clear_audio"}))
        except Exception:
            logger.exception("Failed to notify client of barge-in for turn %s", current_turn_id)

        task_to_cancel.cancel()
        # Do NOT await this inline. Let it clean up in the background, bounded
        # by a timeout, so a stuck HTTP teardown can never freeze the session.
        asyncio.create_task(_reap_cancelled_turn(task_to_cancel, current_turn_id))

        logger.info("Signalled cancel for turn %s (%s) — teardown continues in background", current_turn_id, reason)

        try:
            await locked_send_text(json.dumps({"type": "interrupted", "turn_id": current_turn_id, "reason": reason}))
            await locked_send_text(json.dumps({"type": "clear_audio"}))
        except Exception:
            logger.exception("Failed to notify client of barge-in for turn %s", current_turn_id)

        logger.info("Cancelled turn %s due to %s", current_turn_id, reason)
    async def _reap_cancelled_turn(task: asyncio.Task, turn_id: int):
        try:
            await asyncio.wait_for(task, timeout=5.0)
        except asyncio.CancelledError:
            pass
        except asyncio.TimeoutError:
            logger.error("Turn %s cleanup did not finish within 5s — abandoning it (possible stuck HTTP teardown)", turn_id)
        except Exception:
            logger.exception("Error while reaping cancelled turn %s", turn_id)

    def start_turn(current_audio: bytes):
        nonlocal current_task, current_turn_id
        current_turn_id += 1
        current_task = asyncio.create_task(
            process_turn(
                websocket=websocket,
                current_audio=current_audio,
                turn_id=current_turn_id,
                history=conversation_history,
                cache=cache,
                send_lock=send_lock,   # <-- pass it down
            )
        )

    try:
        while True:
            try:
                message = await websocket.receive()
            except (RuntimeError, WebSocketDisconnect):
                logger.info("Client disconnected.")
                break

            if message.get("type") == "websocket.disconnect":
                logger.info("Client disconnected (explicit disconnect message).")
                break

            try:
                if "bytes" in message:
                    chunk = resample_48k_to_16k(message["bytes"])
                    is_speaking = vad_session.check_vad(chunk)
                    speech_started_this_chunk = is_speaking and not has_active_speech

                    if speech_started_this_chunk and current_task is not None and not current_task.done():
                        await cancel_current_turn("backend barge-in")

                    if is_speaking:
                        if not has_active_speech:
                            speech_started_at = time.time()
                        has_active_speech = True
                        last_speech_timestamp = time.time()

                        if speech_started_at and (time.time() - speech_started_at) >= MAX_UTTERANCE_SEC:
                            current_audio = vad_session.pop_utterance()
                            vad_session.reset()
                            has_active_speech = False
                            last_speech_timestamp = None
                            speech_started_at = None
                            start_turn(current_audio)

                    elif has_active_speech and last_speech_timestamp:
                        silence_duration = time.time() - last_speech_timestamp
                        if silence_duration >= SILENCE_THRESHOLD_SEC:
                            current_audio = vad_session.pop_utterance()
                            vad_session.reset()
                            has_active_speech = False
                            last_speech_timestamp = None
                            speech_started_at = None
                            start_turn(current_audio)

                elif "text" in message:
                    logger.debug("Received text message: %s", message["text"])

            except Exception:
                # THE KEY FIX: never let a single bad message/turn kill the
                # whole connection loop. Log it, keep listening.
                logger.exception("Error handling inbound message; continuing session")

    finally:
        if current_task is not None and not current_task.done():
            current_task.cancel()
            await asyncio.gather(current_task, return_exceptions=True)
        vad_session.reset()