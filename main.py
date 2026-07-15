import os,io
from dotenv import load_dotenv 
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from groq import Groq
from apps.prompts.prompt import SYSTEM_PROMPT

load_dotenv()
app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

groq_client = Groq(api_key=os.getenv("GROQ_API_KEY"))

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    print("User connected their microphone to Groq transcriber!")
    
    try:
        while True: 
            # 1. Catch the audio file sent from the browser
            audio_chunk = await websocket.receive_bytes()
            
            try:
                # Transcribe the audio chunk
                audio_file = ("live_audio.webm", io.BytesIO(audio_chunk)) # Changed extension to webm to match frontend
                translation = groq_client.audio.transcriptions.create(
                    file=audio_file,
                    model="whisper-large-v3",
                    response_format="json",   
                    temperature=0.0           
                )
                
                transcript = translation.text
                print(f"Groq Transcribed: {transcript}")
                await websocket.send_text(transcript)
                
                # needs the full string all at once, not a generator chunk object.
                ttt_response = groq_client.chat.completions.create(
                    model="llama-3.1-8b-instant",  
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
                print(f"LLaMA reply: {ai_text_reply}")
                
                # Optional: Send the text reply back to display in the textarea
                await websocket.send_text(ai_text_reply)

                # Generate the TTS Audio
                tts = groq_client.audio.speech.create(
                    model="canopylabs/orpheus-v1-english",
                    voice="troy",
                    input=ai_text_reply, # Pass the clean string object
                    response_format="wav",
                )
                # send with bytes
                audio_bytes = tts.read()
                # print(f"Sending audio back to frontend: {len(audio_bytes)} bytes")
                await websocket.send_bytes(audio_bytes)
                
            except Exception as groq_err:
                print(f"Groq processing error: {groq_err}")
                await websocket.send_text("[Transcription processing error]")

    except WebSocketDisconnect:
        print("User disconnected gracefully.")
    except Exception as e:
        print(f"Error in loop: {e}")