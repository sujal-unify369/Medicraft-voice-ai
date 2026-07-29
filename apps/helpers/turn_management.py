import asyncio
import json
import logging
from apps.helpers import safe_send_text

logger = logging.getLogger(__name__)


class TurnManager:
    def __init__(
        self,
        websocket,
        history,
        cache,
        send_lock,
        turn_state,
        process_turn,
    ):
        self.websocket = websocket
        self.history = history
        self.cache = cache
        self.send_lock = send_lock
        self.turn_state = turn_state
        self.process_turn = process_turn

        self.current_task = None
        self.current_turn_id = 0


    async def locked_send_text(self,payload: str):
        async with self.send_lock:
            await safe_send_text(self.websocket, payload)

    # Cancel the current turn
    async def cancel_current_turn(self, reason: str):
        if self.current_task is None or self.current_task.done():
            return

        task_to_cancel = self.current_task
        self.current_task = None

        # Mark stale FIRST, before anything else. From this microsecond on,
        # every send_bytes/send_text call in the old tts_pipeline instance
        # will see this and silently no-op, regardless of how long actual
        # task cancellation takes to propagate.
        self.turn_state["active_turn_id"] = -1

        try:
            await self.locked_send_text(
                json.dumps(
                    {
                        "type": "interrupted",
                        "turn_id": self.current_turn_id,
                        "reason": reason,
                    }
                )
            )

            await self.locked_send_text(
                json.dumps({"type": "clear_audio"})
            )

        except Exception:
            logger.exception(
                "Failed to notify client of barge-in for turn %s",
                self.current_turn_id,
            )

        task_to_cancel.cancel()

        asyncio.create_task(
            self._reap_cancelled_turn(
                task_to_cancel,
                self.current_turn_id,
            )
        )

        logger.info(
            "Signalled cancel for turn %s (%s) — teardown continues in background",
            self.current_turn_id,
            reason,
        )

    async def _reap_cancelled_turn(
        self,
        task: asyncio.Task,
        turn_id: int,
        ):
        try:
            await asyncio.wait_for(task, timeout=5.0)

        except asyncio.CancelledError:
            pass

        except asyncio.TimeoutError:
            logger.error(
                "Turn %s cleanup did not finish within 5s — abandoning it (possible stuck HTTP teardown)",
                turn_id,
            )

        except Exception:
            logger.exception(
                "Error while reaping cancelled turn %s",
                turn_id,
            )

    def start_turn(self, current_audio: bytes):
        self.current_turn_id += 1

        self.turn_state["active_turn_id"] = self.current_turn_id

        self.current_task = asyncio.create_task(
            self.process_turn(
                websocket=self.websocket,
                current_audio=current_audio,
                turn_id=self.current_turn_id,
                history=self.history,
                cache=self.cache,
                send_lock=self.send_lock,
                turn_state=self.turn_state,
            )
        )