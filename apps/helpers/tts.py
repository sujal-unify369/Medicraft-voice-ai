import asyncio
import json  
from apps.helpers.sending_text_helper import safe_send_bytes, safe_send_text 

import asyncio
import json

async def tts_pipeline(sentence_queue, websocket, turn_id, client, TTS_MODEL):
    """
    Synthesizes sentences ahead-of-time concurrently while guaranteeing 
    strict in-order streaming delivery of raw PCM bytes to the client.
    """
    tasks: dict[int, asyncio.Task] = {}
    chunk_queues: dict[int, asyncio.Queue] = {}
    idx = 0
    next_to_send = 0
    done_producing = False
    
    # Cap concurrency: Generate max 2 sentences ahead to protect memory/rate limits
    concurrency_limit = asyncio.Semaphore(2)

    async def synth(text: str, chunk_queue: asyncio.Queue):
        async with concurrency_limit:
            try:
                # FIX 1: Use "pcm" (raw PCM 16-bit mono) instead of "wav". 
                # This eliminates repetitive WAV headers that cause audio pops on iOS.
                async with client.audio.speech.with_streaming_response.create(
                    model=TTS_MODEL,
                    input=text,
                    voice="af_heart",
                    response_format="pcm", # Raw PCM chunks
                ) as response:
                    async for audio_chunk in response.iter_bytes(chunk_size=1024):
                        await chunk_queue.put(audio_chunk)
            except Exception as e:
                print(f"[TTS synth error] {e}")
            finally:
                await chunk_queue.put(None)  # Sentinel: sentence complete

    async def dispatch_sentences():
        nonlocal idx, done_producing
        while True:
            sentence = await sentence_queue.get()
            if sentence is None:
                done_producing = True
                break
            
            # Skip empty whitespace strings
            if not sentence.strip():
                continue

            cq = asyncio.Queue()
            chunk_queues[idx] = cq
            tasks[idx] = asyncio.create_task(synth(sentence, cq))
            idx += 1

    dispatcher = asyncio.create_task(dispatch_sentences())

    try:
        # Loop until producer is done AND all sentences are sent
        while not (done_producing and next_to_send >= idx):
            # Wait until the next in-order sentence queue is created
            if next_to_send not in chunk_queues:
                await asyncio.sleep(0.005) # 5ms polling pause
                continue

            cq = chunk_queues[next_to_send]
            first_chunk = True
            
            try:
                while True:
                    chunk = await cq.get()
                    if chunk is None:
                        break # Sentinel reached
                    
                    if first_chunk:
                        # Send metadata frame on the start of a turn/sentence
                        await safe_send_text(
                            websocket, 
                            json.dumps({"type": "audio_meta", "turn_id": turn_id, "format": "pcm_16000_mono"})
                        )
                        first_chunk = False
                        
                    # Stream raw PCM audio directly over WebSocket
                    await safe_send_bytes(websocket, chunk)
                    
            except Exception as e:
                print(f"[TTS send error] {e}")
                await safe_send_text(
                    websocket, 
                    json.dumps({"type": "error", "text": "Audio streaming failed"})
                )
            finally:
                chunk_queues.pop(next_to_send, None)
                tasks.pop(next_to_send, None)
                next_to_send += 1

    finally:
        # Cleanup tasks on cancellation / completion
        dispatcher.cancel()
        for t in tasks.values():
            t.cancel()