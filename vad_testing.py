import os
import wave
import numpy as np
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from scipy.signal import resample_poly

app = FastAPI()

# Output folder where your saved .wav files will go
OUTPUT_DIR = "recorded_audio"
os.makedirs(OUTPUT_DIR, exist_ok=True)

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    print("Client connected!")

    # Buffer to accumulate incoming raw PCM bytes for the entire session
    accumulated_pcm_bytes = bytearray()
    
    # Standard desktop browsers record audio at 44.1kHz or 48kHz by default
    CLIENT_SAMPLE_RATE = 44100 
    TARGET_SAMPLE_RATE = 16000

    try:
        while True:
            # 1. Receive raw binary PCM chunk (Int16) sent by JS web worker
            message = await websocket.receive()

            if "bytes" in message and message["bytes"]:
                chunk = message["bytes"]
                accumulated_pcm_bytes.extend(chunk)

            # 2. Handle text signals (e.g., frontend user explicitly clicks "Stop")
            elif "text" in message:
                if message["text"] == "stop":
                    print("Received stop signal from client.")
                    break

    except WebSocketDisconnect:
        print("Client disconnected.")

    finally:
        # Save the audio recorded so far if we received data
        if len(accumulated_pcm_bytes) > 0:
            print("Saving session audio to .wav file...")

            # --- A. Convert Raw Int16 PCM Bytes -> NumPy Array ---
            raw_audio_int16 = np.frombuffer(accumulated_pcm_bytes, dtype=np.int16)

            # --- B. Resample from 44.1 kHz down to 16 kHz ---
            # resample_poly is fast and avoids audio distortion artifacts
            audio_float = raw_audio_int16.astype(np.float32)
            resampled_float = resample_poly(audio_float, TARGET_SAMPLE_RATE, CLIENT_SAMPLE_RATE)
            
            # Clip and convert back to Int16
            resampled_int16 = np.clip(resampled_float, -32768, 32767).astype(np.int16)

            # --- C. Write out as a standard playable .wav file ---
            file_path = os.path.join(OUTPUT_DIR, "output.wav")
            
            with wave.open(file_path, "wb") as wav_file:
                wav_file.setnchannels(1)             # Mono audio
                wav_file.setsampwidth(2)             # 16-bit (2 bytes per sample)
                wav_file.setframerate(TARGET_SAMPLE_RATE) # 16,000 Hz
                wav_file.writeframes(resampled_int16.tobytes())

            print(f"Success! Audio saved to: {os.path.abspath(file_path)}")
