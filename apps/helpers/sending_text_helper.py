"""
WebSocket utility helpers.

Safe wrappers for sending data over WebSocket connections that
prevent crashes when a background task tries to write to a
socket that has already been closed by the client.
"""

import logging
from fastapi import WebSocket
from starlette.websockets import WebSocketState

logger = logging.getLogger("voice_pipeline")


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


async def safe_send_bytes(websocket: WebSocket, payload: bytes):
    """Send bytes only if the socket is still connected."""
    if websocket.client_state != WebSocketState.CONNECTED:
        return
    try:
        await websocket.send_bytes(payload)
    except Exception:
        logger.debug("send_bytes failed; socket likely closed mid-send")
