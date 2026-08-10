import asyncio
import json
import logging
from openai import AsyncOpenAI
from apps.config import OPENROUTER_API_KEY

logger = logging.getLogger("voice_pipeline-tts.py")


class TTS:
    def __init__(self): 
        self.voice_client = AsyncOpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=OPENROUTER_API_KEY
        )
    async def tts_pipeline(self,sentence_queue, websocket, turn_id, TTS_MODEL, send_lock: asyncio.Lock, turn_state: dict):
        from apps.helpers import safe_send_bytes, safe_send_text
        """
        Synthesizes sentences ahead-of-time concurrently while guaranteeing
        strict in-order streaming delivery of raw PCM bytes to the client.

        send_lock is the same lock shared by the whole websocket connection
        (main receive loop + process_turn + this pipeline) so writes to the
        socket never interleave — concurrent writes to a Starlette WebSocket
        are not safe and were previously causing intermittent send errors
        that killed the whole connection loop, especially during barge-in.
        """
        logger.info("Entering TTS pipeline (turn_id=%s)", turn_id)
        tasks: dict[int, asyncio.Task] = {}
        chunk_queues: dict[int, asyncio.Queue] = {}
        idx = 0
        next_to_send = 0
        done_producing = False

        # Event-based waiting instead of polling
        new_sentence_event = asyncio.Event()

        # Cap concurrency: Generate max 2 sentences ahead to protect memory/rate limits
        concurrency_limit = asyncio.Semaphore(2)

        async def send_text(payload: str):
            if turn_state["active_turn_id"] != turn_id:
                return
            async with send_lock:
                await safe_send_text(websocket, payload)

        async def send_bytes(payload: bytes):
            if turn_state["active_turn_id"] != turn_id:
                return
            async with send_lock:
                await safe_send_bytes(websocket, payload)

        async def synth(text: str, chunk_queue: asyncio.Queue):
            async with concurrency_limit:
                try:
                    logger.debug("Starting TTS synthesis: %r", text)
                    # Increased timeout to accommodate retries (3+6+12=21s max)
                    await asyncio.wait_for(_do_synth(text, chunk_queue), timeout=25.0)

                except asyncio.CancelledError:
                    logger.info("TTS synthesis cancelled")
                    raise

                except asyncio.TimeoutError:
                    logger.error("TTS synthesis for %r exceeded overall 25s deadline — aborting", text)

                except Exception:
                    logger.exception("TTS synthesis failed")

                finally:
                    await chunk_queue.put(None)

        async def _do_synth(text: str, chunk_queue: asyncio.Queue):
            """The actual connect+stream work with retry logic for slow chunks."""
            async with self.voice_client.audio.speech.with_streaming_response.create(
                model=TTS_MODEL,
                input=text,
                voice="af_heart",
                response_format="pcm",
            ) as response:
                logger.debug("Streaming voice started")
                byte_iter = response.iter_bytes(chunk_size=4096)  # Increased from 1024
                CHUNK_TIMEOUT_S = 6.0  # Base timeout - increased for larger chunks
                MAX_RETRIES = 3

                while True:
                    chunk_received = False
                    # Retry loop with exponential backoff
                    for attempt in range(MAX_RETRIES):
                        try:
                            # Exponential backoff: 3s, 6s, 12s
                            timeout = CHUNK_TIMEOUT_S * (2 ** attempt)
                            logger.debug("TTS: Attempting chunk %d with %ds timeout", attempt + 1, int(timeout))
                            audio_chunk = await asyncio.wait_for(
                                byte_iter.__anext__(), timeout=timeout
                            )
                            await chunk_queue.put(audio_chunk)
                            chunk_received = True
                            logger.debug("TTS: Chunk received successfully on attempt %d", attempt + 1)
                            break
                        except StopAsyncIteration:
                            logger.debug("TTS stream completed normally")
                            return
                        except asyncio.CancelledError:
                            logger.info("TTS synthesis cancelled")
                            raise
                        except asyncio.TimeoutError:
                            if attempt < MAX_RETRIES - 1:
                                logger.warning(
                                    "TTS chunk timeout (attempt %d/%d) for %r — retrying with %ds timeout...",
                                    attempt + 1, MAX_RETRIES, text[:50], int(CHUNK_TIMEOUT_S * (2 ** (attempt + 1)))
                                )
                                continue
                            else:
                                logger.error(
                                    "TTS provider stalled after %d retries for %r — aborting",
                                    MAX_RETRIES, text[:50]
                                )
                                return

                    if not chunk_received:
                        logger.error("TTS: No chunk received after %d retries for %r", MAX_RETRIES, text[:50])
                        break


        async def dispatch_sentences():
            nonlocal idx, done_producing
            try:
                while True:
                    sentence = await sentence_queue.get()

                    if sentence is None:
                        break

                    if not sentence.strip():
                        continue

                    cq = asyncio.Queue()
                    chunk_queues[idx] = cq
                    tasks[idx] = asyncio.create_task(synth(sentence, cq))
                    # Signal that new sentence is available
                    new_sentence_event.set()
                    logger.debug("Dispatched sentence idx=%d", idx)
                    idx += 1

            except asyncio.CancelledError:
                logger.info("Sentence dispatcher cancelled")
                raise

            except Exception:
                logger.exception("Sentence dispatcher failed")

            finally:
                done_producing = True

        dispatcher = asyncio.create_task(dispatch_sentences())

        try:
            # Loop until producer is done AND all sentences are sent
            while not (done_producing and next_to_send >= idx):
                if next_to_send not in chunk_queues:
                    if done_producing:
                        break
                    # Event-based waiting instead of polling
                    new_sentence_event.clear()
                    try:
                        await asyncio.wait_for(new_sentence_event.wait(), timeout=0.1)
                    except asyncio.TimeoutError:
                        continue
                    continue

                cq = chunk_queues[next_to_send]
                first_chunk = True

                try:
                    while True:
                        chunk = await cq.get()
                        if chunk is None:
                            break  # Sentinel reached

                        if first_chunk:
                            await send_text(
                                json.dumps({"type": "audio_meta", "turn_id": turn_id, "format": "pcm_16000_mono"})
                            )
                            first_chunk = False

                        await send_bytes(chunk)

                except asyncio.CancelledError:
                    raise

                except Exception:
                    logger.exception("TTS send error for sentence idx=%d", next_to_send)
                    try:
                        await send_text(
                            json.dumps({"type": "error", "text": "Audio streaming failed"})
                        )
                    except Exception:
                        logger.exception("Failed to notify client of streaming error")

                    # NOTE: deliberately NOT cancelling the synth task here.
                    # Cancelling mid-stream can hang tearing down the in-flight
                    # HTTP connection, which holds the concurrency semaphore open
                    # and stalls every subsequent sentence. Let it finish naturally
                    # in the background; its chunk_queue is simply abandoned.

                finally:
                    chunk_queues.pop(next_to_send, None)
                    tasks.pop(next_to_send, None)
                    next_to_send += 1

        finally:
            logger.info("Cleaning up TTS pipeline (turn_id=%s)", turn_id)

            dispatcher.cancel()
            await asyncio.gather(dispatcher, return_exceptions=True)

            for t in tasks.values():
                if not t.done():
                    t.cancel()

            if tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks.values(), return_exceptions=True),
                        timeout=4.0,
                    )
                except asyncio.TimeoutError:
                    logger.error(
                        "TTS synth task(s) did not finish cancelling within 4s "
                        "(turn_id=%s) — abandoning; likely a stuck HTTP teardown",
                        turn_id,
                    )

            logger.info("TTS pipeline cleanup complete (turn_id=%s)", turn_id)