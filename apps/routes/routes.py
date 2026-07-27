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

from apps.config import WS_AUTH_TOKEN, MAX_AUDIO_CHUNK_SIZE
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
    # ── Optional auth check ──────────────────────────────────────────
    if WS_AUTH_TOKEN and WS_AUTH_TOKEN.strip():
        token = websocket.query_params.get("token")
        if token != WS_AUTH_TOKEN:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()

    # ── Per-connection state (this is the fix: all of this MUST live ──
    # ── inside the handler, never at module scope) ────────────────────
    vad_session = VADSession(sample_rate=16000)
    conversation_history = []
    cache = {"summary": "None"}

    current_task: asyncio.Task | None = None
    current_turn_id: int = 0

    SILENCE_THRESHOLD_SEC = 0.7
    last_speech_timestamp = None
    has_active_speech = False

    def start_turn(current_audio: bytes):
        """Bump turn id, cancel any in-flight task, launch process_turn."""
        nonlocal current_task, current_turn_id
        current_turn_id += 1
        if current_task is not None and not current_task.done():
            current_task.cancel()
        current_task = asyncio.create_task(
            process_turn(
                websocket=websocket,
                current_audio=current_audio,
                turn_id=current_turn_id,
                history=conversation_history,
                cache=cache,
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

            if "bytes" in message:
                chunk = message["bytes"]
                chunk = resample_48k_to_16k(chunk)
                is_speaking = vad_session.check_vad(chunk)

                # Edge-triggered barge-in: fire only on the transition into
                # speech, not on every chunk while the user keeps talking.
                speech_started_this_chunk = is_speaking and not has_active_speech

                if speech_started_this_chunk and current_task is not None and not current_task.done():
                    current_task.cancel()
                    logger.info("Cancelled turn %s due to backend barge-in", current_turn_id)
                    await safe_send_text(
                        websocket,
                        json.dumps({"type": "interrupted", "turn_id": current_turn_id})
                    )

                if is_speaking:
                    has_active_speech = True
                    last_speech_timestamp = time.time()

                    # Safety cap — force-finalize instead of dropping audio.
                   

                elif has_active_speech and last_speech_timestamp:
                    silence_duration = time.time() - last_speech_timestamp

                    if silence_duration >= SILENCE_THRESHOLD_SEC:
                        current_audio = vad_session.pop_utterance()
                        vad_session.reset()  # clears Silero's internal RNN state too
                        has_active_speech = False
                        last_speech_timestamp = None
                        start_turn(current_audio)

            elif "text" in message:
                # Handle client control messages (ping, end-call, mute, etc.)
                # if/when your frontend sends any. No-op for now.
                logger.debug("Received text message: %s", message["text"])

    finally:
        # Always clean up on disconnect/error so no task or VAD state leaks
        # into the next connection or keeps running after the client left.
        if current_task is not None and not current_task.done():
            current_task.cancel()
        vad_session.reset()