"""Audio conversion utilities for STT processing."""
import io
import wave
import numpy as np
from scipy.signal import resample_poly


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000, channels: int = 1, sample_width: int = 2) -> bytes:
    """Convert raw PCM bytes to WAV format."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    buf.seek(0)
    return buf.read()


def resample_48k_to_16k(pcm_bytes: bytes) -> bytes:
    """
    Convert 48 kHz 16-bit PCM mono to 16 kHz 16-bit PCM mono.

    LATENCY OPTIMIZATION: Combined float32 operations for efficiency.

    Input:
        pcm_bytes: raw PCM16 little-endian @ 48000 Hz

    Returns:
        raw PCM16 little-endian @ 16000 Hz
    """

    if not pcm_bytes:
        return b""

    # Combined operations: bytes -> int16 -> float32 -> resample -> PCM16
    audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    audio = resample_poly(audio, up=1, down=3)
    audio = np.clip(audio, -1.0, 1.0)
    return (audio * 32767).astype(np.int16).tobytes()
