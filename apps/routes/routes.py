"""
WebSocket and HTTP routing for the Voice-AI application.

Defines the `/ws` WebSocket endpoint which handles connection lifecycle,
barge-in interruption events, client-side stop-and-process messages,
and hand-off to the workflow layer.
"""

import json
import logging
import asyncio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from starlette.websockets import WebSocketState

from apps.config import WS_AUTH_TOKEN, MAX_AUDIO_CHUNK_SIZE
from apps.helpers.helpers import safe_send_text
from apps.workflows.workflows import process_turn

logger = logging.getLogger("voice_pipeline")

router = APIRouter(tags=["Voice AI"])


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # ── Optional auth check ──────────────────────────────────────────
    if WS_AUTH_TOKEN:
        token = websocket.query_params.get("token")
        if token != WS_AUTH_TOKEN:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()

    audio_bytes = b""          # Accumulates incoming mic audio chunks
    conversation_history = []  # [{"role": "user"/"assistant", "content": ...}, ...]
    cache = {"summary": "None"}  # Optimization cache (e.g. background summary tasks)

    current_task: asyncio.Task | None = None
    current_turn_id: int | None = None

    try:
        while True:
            try:
                message = await websocket.receive()
            except RuntimeError:
                # Treated as a disconnect if Starlette infers the socket is gone
                logger.info("Client disconnected (detected via failed receive).")
                break

            # ── 1. Accumulate binary audio data ───────────────────────
            if "bytes" in message:
                audio_bytes += message["bytes"]
                if len(audio_bytes) > MAX_AUDIO_CHUNK_SIZE:
                    logger.warning("Audio chunk exceeded max size, dropping buffer")
                    await safe_send_text(
                        websocket,
                        json.dumps({
                            "type": "error",
                            "text": "Audio chunk too large, discarded"
                        })
                    )
                    audio_bytes = b""
                continue

            # ── 2. Handle control/text messages ────────────────────────
            if "text" not in message:
                continue

            data = json.loads(message["text"])
            msg_type = data.get("type")

            # ── Barge-in: client detected the user speaking over the AI ──
            if msg_type == "interrupt":
                interrupt_turn_id = data.get("turn_id")
                if (
                    current_task is not None
                    and not current_task.done()
                    and interrupt_turn_id == current_turn_id
                ):
                    current_task.cancel()
                    logger.info("Cancelled turn %s due to barge-in", interrupt_turn_id)
                await safe_send_text(
                    websocket,
                    json.dumps({
                        "type": "interrupted",
                        "turn_id": interrupt_turn_id
                    })
                )
                continue

            # ── New user utterance ready to process ───────────────────
            if msg_type == "stop_and_process":
                if not audio_bytes:
                    continue

                # Snapshot and reset the accumulator immediately
                current_audio = audio_bytes
                audio_bytes = b""

                turn_id = data.get("turn_id")

                # Safety net: cancel any previous turn's task if it is still running
                if current_task is not None and not current_task.done():
                    current_task.cancel()

                current_turn_id = turn_id
                current_task = asyncio.create_task(
                    process_turn(
                        websocket=websocket,
                        current_audio=current_audio,
                        turn_id=turn_id,
                        history=conversation_history,
                        cache=cache
                    )
                )
                continue

    except WebSocketDisconnect:
        logger.info("Client disconnected.")

    finally:
        # Prevent leaving a dangling task writing to a dead socket
        if current_task is not None and not current_task.done():
            current_task.cancel()
