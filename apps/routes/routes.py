"""
WebSocket and HTTP routing for the Voice-AI application.

Handles VAD and barge-in completely on the server side.
"""

import json
import logging
import asyncio
import time
import os
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status
from fastapi.responses import HTMLResponse

from apps.config import WS_AUTH_TOKEN
from apps.helpers import resample_48k_to_16k,VADSession,TurnManager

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

    # LATENCY OPTIMIZATION: Dedicated thread pool for audio processing
    # Prevents audio operations from competing with other tasks
    audio_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="audio_proc")

    vad_session = VADSession(sample_rate=16000)
    conversation_history = []
    cache = {"summary": "None"}

    # Single lock shared by EVERY sender on this connection (main loop,
    # process_turn, tts_pipeline) so sends never interleave/race.
    send_lock = asyncio.Lock()

    current_task: asyncio.Task | None = None

    # LATENCY OPTIMIZATION: Reduced from 200ms to 150ms
    SILENCE_THRESHOLD_SEC = 0.15
    MAX_UTTERANCE_SEC = 20.0
    last_speech_timestamp = None
    speech_started_at = None
    has_active_speech = False
    turn_state = {"active_turn_id": 0}

    # async def locked_send_text(payload: str):
    #     async with send_lock:
    #         await safe_send_text(websocket, payload)

       # Single shared mutable dict — the one source of truth for "which turn
    # is currently allowed to send audio." Checked by every sender in
    # tts_pipeline before it puts a single byte on the wire.

    # async def cancel_current_turn(reason: str):
    #     nonlocal current_task
    #     if current_task is None or current_task.done():
    #         return

    #     task_to_cancel = current_task
    #     current_task = None

    #     # Mark stale FIRST, before anything else. From this microsecond on,
    #     # every send_bytes/send_text call in the old tts_pipeline instance
    #     # will see this and silently no-op, regardless of how long actual
    #     # task cancellation takes to propagate.
    #     turn_state["active_turn_id"] = -1

    #     try:
    #         await locked_send_text(json.dumps({"type": "interrupted", "turn_id": current_turn_id, "reason": reason}))
    #         await locked_send_text(json.dumps({"type": "clear_audio"}))
    #     except Exception:
    #         logger.exception("Failed to notify client of barge-in for turn %s", current_turn_id)

    #     task_to_cancel.cancel()
    #     asyncio.create_task(_reap_cancelled_turn(task_to_cancel, current_turn_id))
    #     logger.info("Signalled cancel for turn %s (%s) — teardown continues in background", current_turn_id, reason)

    # async def _reap_cancelled_turn(task: asyncio.Task, turn_id: int):
    #     try:
    #         await asyncio.wait_for(task, timeout=5.0)
    #     except asyncio.CancelledError:
    #         pass
    #     except asyncio.TimeoutError:
    #         logger.error("Turn %s cleanup did not finish within 5s — abandoning it (possible stuck HTTP teardown)", turn_id)
    #     except Exception:
    #         logger.exception("Error while reaping cancelled turn %s", turn_id)

    # def start_turn(current_audio: bytes):
    #     nonlocal current_task, current_turn_id
    #     current_turn_id += 1
    #     turn_state["active_turn_id"] = current_turn_id   # this turn is now the only one allowed to send
    #     current_task = asyncio.create_task(
    #         process_turn(
    #             websocket=websocket,
    #             current_audio=current_audio,
    #             turn_id=current_turn_id,
    #             history=conversation_history,
    #             cache=cache,
    #             send_lock=send_lock,
    #             turn_state=turn_state,   # <-- pass it down
    #         )
    #     )



    #-----------------------------------------
    # making object of turn session here
    #-----------------------------------------
    turn_session = TurnManager(
        websocket,
        conversation_history,
        cache,
        send_lock,
        turn_state,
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
                # heart of barge-in and main program.
                if "bytes" in message:
                    # Both of these do real CPU work (numpy/scipy resampling,
                    # a torch forward pass). Running them inline blocks the
                    # single event loop, which delays *everything* else on
                    # this connection — including TTS bytes already queued
                    # to go out and the next websocket.receive(). Push them
                    # to the dedicated audio executor so the loop stays free.
                    loop = asyncio.get_running_loop()
                    chunk = await loop.run_in_executor(audio_executor, resample_48k_to_16k, message["bytes"])
                    is_speaking = await loop.run_in_executor(audio_executor, vad_session.check_vad, chunk)
                    speech_started_this_chunk = is_speaking and not has_active_speech
                    if speech_started_this_chunk:
                        if current_task is not None and not current_task.done():
                            await turn_session.cancel_current_turn("backend barge-in")
                        else:
                            # No live task to cancel, but the client's audio player may still
                            # be working through a backlog of already-sent, already-scheduled
                            # chunks from the turn that just finished on the backend. Tell it
                            # to stop regardless — this is a no-op if nothing's playing.
                            try:
                                await turn_session.locked_send_text(json.dumps({"type": "clear_audio"}))
                            except Exception:
                                logger.exception("Failed to send trailing clear_audio on speech onset")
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
                            turn_session.start_turn(current_audio)

                    elif has_active_speech and last_speech_timestamp:
                        silence_duration = time.time() - last_speech_timestamp
                        if silence_duration >= SILENCE_THRESHOLD_SEC:
                            current_audio = vad_session.pop_utterance()
                            vad_session.reset()
                            has_active_speech = False
                            last_speech_timestamp = None
                            speech_started_at = None
                            turn_session.start_turn(current_audio)

                elif "text" in message:
                    try:
                        data = json.loads(message["text"])
                        if data.get("type") == "client_speech_hint":
                            if current_task is not None and not current_task.done():
                                await turn_session.cancel_current_turn("client amplitude hint")
                            else:
                                try:
                                    await turn_session.locked_send_text(json.dumps({"type": "clear_audio"}))
                                except Exception:
                                    logger.exception("Failed to send trailing clear_audio on client hint")
                    except Exception:
                        pass

            except Exception:
                # THE KEY FIX: never let a single bad message/turn kill the
                # whole connection loop. Log it, keep listening.
                logger.exception("Error handling inbound message; continuing session")

    finally:
        if current_task is not None and not current_task.done():
            current_task.cancel()
            await asyncio.gather(current_task, return_exceptions=True)
        vad_session.reset()
        audio_executor.shutdown(wait=True)
        audio_executor.shutdown(wait=True)