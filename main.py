import os
import io
import json
import traceback

from dotenv import load_dotenv 
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from openai import OpenAI
from groq import Groq
from apps.prompts.prompt import SYSTEM_PROMPT

load_dotenv()
app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Max audio chunk size: 10 MB
MAX_AUDIO_CHUNK_SIZE = 10 * 1024 * 1024

client = OpenAI(
    base_url="https://openrouter.ai/api/v1",
    api_key=os.getenv("OPENROUTER_API_KEY")
)
groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        while True: 
            # 1. Catch the audio file sent from the browser
            audio_chunk = await websocket.receive_bytes()

            # Validate audio chunk before processing
            if not audio_chunk:
                print("Received empty audio chunk, skipping.")
                await websocket.send_text(json.dumps({"type": "empty_chunk", "text": "Empty audio chunk received"}))
                continue

            if len(audio_chunk) > MAX_AUDIO_CHUNK_SIZE:
                print(f"Audio chunk too large: {len(audio_chunk)} bytes (max {MAX_AUDIO_CHUNK_SIZE})")
                await websocket.send_text(json.dumps({"type": "error", "text": "Audio chunk too large"}))
                continue

            # --- Step 1: Transcribe audio via Groq Whisper ---
            try:
                audio_file = ("live_audio.webm", io.BytesIO(audio_chunk))
                translation = groq_client.audio.transcriptions.create(
                    file=audio_file,
                    model="whisper-large-v3",
                    response_format="json",   
                    temperature=0.0           
                )
                transcript = translation.text
                await websocket.send_text(json.dumps({"type": "transcription", "text": transcript}))
            except Exception as e:
                print(f"[Transcription error] {e}")
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "Transcription failed"}))
                continue

            # --- Step 2: Generate text reply via OpenRouter LLM ---
            try:
                ttt_response = client.chat.completions.create(
                    model="openai/gpt-oss-safeguard-20b",  
                    temperature=0.6,               
                    max_tokens=300,                
                    messages=[
                        {
                            "role": "system",
                            "content": SYSTEM_PROMPT
                        },
                        {
                            "role": "user", 
                            "content": transcript
                        }
                    ],
                )
                ai_text_reply = ttt_response.choices[0].message.content
                print(f"AI reply: {ai_text_reply}")
                await websocket.send_text(json.dumps({"type": "response", "text": ai_text_reply}))
            except Exception as e:
                print(f"[LLM error] {e}")
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "AI text generation failed"}))
                continue

            # --- Step 3: Generate TTS audio via OpenRouter ---
            try:
                tts = client.audio.speech.create(
                    model="mistralai/voxtral-mini-tts-2603",
                    input=ai_text_reply,
                    voice="alloy",
                    response_format="mp3",
                )
                audio_bytes = tts.read()
                await websocket.send_bytes(audio_bytes)
            except Exception as e:
                print(f"[TTS error] {e}")
                traceback.print_exc()
                await websocket.send_text(json.dumps({"type": "error", "text": "Audio generation failed"}))
                continue

    except WebSocketDisconnect:
        print("User disconnected gracefully.")
    except Exception as e:
        print(f"Error in loop: {e}")