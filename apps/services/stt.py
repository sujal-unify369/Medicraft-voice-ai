import asyncio
import logging
import io
import json
from apps.config import STT_MODEL
from groq import AsyncGroq
from apps.config import GROQ_API_KEY

logger = logging.getLogger("stt-workflow")

class STT:
    # initialise groq
    def __init__(self):
        self.groq_client = AsyncGroq(api_key=GROQ_API_KEY) 


    async def stt_pipeline(self,current_audio, turn_state, send_lock, websocket, turn_id):
        from apps.helpers import send_text
        try:
            # --- Step 1: Speech-to-text ---
            from apps.helpers.stt_helper import pcm_to_wav_bytes
            wav_bytes = pcm_to_wav_bytes(current_audio, sample_rate=16000)
            audio_file = ("live_audio.wav", io.BytesIO(wav_bytes))

            size_in_kb = len(wav_bytes) / 1024
            logger.info(f"Audio chunk size: {size_in_kb:.2f} KB")
            logger.info("Generating trascripsion")
            transcription = await self.groq_client.audio.transcriptions.create(
                file=audio_file,
                model=STT_MODEL,
                response_format="json",
                temperature=0.0,
            )
            transcript = (transcription.text or "").strip()
            await send_text(json.dumps({"type": "transcription", "text": transcript}), turn_state, send_lock, websocket, turn_id)

            if not transcript:
                logger.warning("Empty transcript; skipping LLM/TTS for turn %s", turn_id)
                return
            return transcript
        except Exception as e:
            logger.error(f"There is some exception : {e}")
