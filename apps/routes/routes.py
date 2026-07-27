"""
WebSocket and HTTP routing for the Voice-AI application.

Handles VAD and barge-in completely on the server side.
"""

import json
import logging
import asyncio
import time
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from apps.config import WS_AUTH_TOKEN, MAX_AUDIO_CHUNK_SIZE
from apps.helpers import safe_send_text, check_vad
from apps.workflows import process_turn

from fastapi.responses import HTMLResponse
import os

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

    audio_bytes = b""          # Accumulates speech audio
    conversation_history = []  # [{"role": "user"/"assistant", "content": ...}]
    cache = {"summary": "None"}

    current_task: asyncio.Task | None = None
    current_turn_id: int = 0

    # VAD & Silence tracking variables
    SILENCE_THRESHOLD_SEC = 0.7  # Silence duration to consider user done
    last_speech_timestamp = None
    has_active_speech = False

    try:
        while True:
            try:
                message = await websocket.receive()
            except RuntimeError:
                logger.info("Client disconnected (detected via failed receive).")
                break

            # ── 1. Process Incoming Audio Bytes ──────────────────────────
            if "bytes" in message:
                chunk = message["bytes"]
                is_speaking = check_vad(chunk)

                # ── BARGE-IN: User speaks while AI task is running ──────
                if is_speaking and current_task is not None and not current_task.done():
                    current_task.cancel()
                    logger.info("Cancelled turn %s due to backend barge-in", current_turn_id)
                    
                    # Notify frontend to stop current playback instantly
                    await safe_send_text(
                        websocket,
                        json.dumps({
                            "type": "interrupted",
                            "turn_id": current_turn_id
                        })
                    )

                # ── VAD ACCUMULATION & SILENCE TIMEOUT ─────────────────
                if is_speaking:
                    audio_bytes += chunk
                    has_active_speech = True
                    last_speech_timestamp = time.time()

                    # Drop buffer if it exceeds max safety limit
                    if len(audio_bytes) > MAX_AUDIO_CHUNK_SIZE:
                        logger.warning("Audio chunk exceeded max size, dropping buffer")
                        audio_bytes = b""
                        has_active_speech = False
                
                elif has_active_speech and last_speech_timestamp:
                    # User stopped speaking; check if silence threshold met
                    silence_duration = time.time() - last_speech_timestamp
                    
                    if silence_duration >= SILENCE_THRESHOLD_SEC:
                        # ── TRIGGER TURN PROCESS ─────────────────────────
                        current_audio = audio_bytes
                        audio_bytes = b""
                        has_active_speech = False
                        last_speech_timestamp = None

                        current_turn_id += 1
                        
                        # Cancel any leftover task as a safety net
                        if current_task is not None and not current_task.done():
                            current_task.cancel()

                        # Dispatch workflow execution
                        current_task = asyncio.create_task(
                            process_turn(
                                websocket=websocket,
                                current_audio=current_audio,
                                turn_id=current_turn_id,
                                history=conversation_history,
                                cache=cache
                            )
                        )

    except WebSocketDisconnect:
        logger.info("Client disconnected.")

    finally:
        # Cleanup tasks on disconnect
        if current_task is not None and not current_task.done():
            current_task.cancel()
