import torch
import numpy as np
import io
import wave

model, utils = torch.hub.load(
    repo_or_dir='snakers4/silero-vad',
    model='silero_vad',
    force_reload=False
)

VAD_WINDOW_SAMPLES = 512  # required window size for 16kHz

def check_vad(chunk: bytes, sample_rate: int = 16000, threshold: float = 0.5) -> bool:
    required_bytes = VAD_WINDOW_SAMPLES * 2  # int16 = 2 bytes/sample

    if not chunk or len(chunk) < required_bytes:
        return False

    try:
        audio_int16 = np.frombuffer(chunk, dtype=np.int16)

        # Enforce exact window size Silero expects
        if len(audio_int16) != VAD_WINDOW_SAMPLES:
            audio_int16 = audio_int16[:VAD_WINDOW_SAMPLES]

        audio_float32 = audio_int16.astype(np.float32) / 32768.0
        tensor_audio = torch.from_numpy(audio_float32)

        with torch.no_grad():
            speech_prob = model(tensor_audio, sample_rate).item()

        return speech_prob > threshold

    except Exception as e:
        print(f"[VAD ERROR] {e}")  
        return False 


# to convert the audio
def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1, sample_width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)  # 2 bytes = 16-bit
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    buf.seek(0)
    return buf.read()