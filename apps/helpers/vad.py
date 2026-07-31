import torch
import numpy as np
from collections import deque

model, utils = torch.hub.load(
    repo_or_dir="snakers4/silero-vad",
    model="silero_vad",
    force_reload=False,
    trust_repo=True,
)
(get_speech_timestamps, save_audio, read_audio, VADIterator, collect_chunks) = utils

BYTES_PER_SAMPLE = 2
PRE_BUFFER_MS = 300
TARGET_RMS = 0.05
MAX_GAIN = 3.0
GAIN_SMOOTHING_WINDOW_MS = 250  # rolling window for RMS estimate, avoids per-window flicker


class VADSession:
    """One instance PER WEBSOCKET CONNECTION. Never share across calls."""

    def __init__(self, sample_rate: int = 16000):
        if sample_rate not in (8000, 16000):
            raise ValueError("Only 8kHz and 16kHz are supported by Silero VAD")

        self.sample_rate = sample_rate
        self.window_samples = 256 if sample_rate == 8000 else 512
        self.required_window_bytes = self.window_samples * BYTES_PER_SAMPLE

        self.vad_iterator = VADIterator(
            model=model,
            threshold=0.8,
            sampling_rate=sample_rate,
            # This is the REAL floor on "how long after the user stops
            # talking before we start responding" — is_currently_speaking
            # only flips False once Silero internally confirms this much
            # silence, and routes.py's SILENCE_THRESHOLD_SEC check only
            # ever runs afterward (so it can't reduce latency below this).
            # 600ms was conservative; 300-350ms is still enough to avoid
            # cutting off short pauses mid-sentence in practice, since
            # `check_vad`'s "resume if it was just a flicker" logic below
            # will reattach a fresh speech burst to the same utterance
            # buffer if it comes back quickly.
            min_silence_duration_ms=320,
            speech_pad_ms=250,
        )

        self.pre_buffer_bytes = int(sample_rate * (PRE_BUFFER_MS / 1000) * BYTES_PER_SAMPLE)

        self.is_currently_speaking = False
        self.audio_bytes_buffer = b""
        self.pre_speech_buffer = deque()
        self.speech_audio_buffer = b""

        # Rolling window of recent float32 samples, used only for gain smoothing
        self._gain_window_samples = int(sample_rate * (GAIN_SMOOTHING_WINDOW_MS / 1000))
        self._recent_samples = deque(maxlen=self._gain_window_samples)

    def _apply_soft_gain(self, audio_float32: np.ndarray) -> np.ndarray:
        # Feed this window into the rolling buffer, then estimate RMS over
        # the whole recent window instead of just this ~16-32ms slice.
        self._recent_samples.extend(audio_float32.tolist())
        recent = np.array(self._recent_samples, dtype=np.float32)
        rms = np.sqrt(np.mean(recent ** 2)) + 1e-9
        gain = min(TARGET_RMS / rms, MAX_GAIN)
        return np.clip(audio_float32 * gain, -1.0, 1.0)

    def check_vad(self, chunk: bytes) -> bool:
        """Returns current speaking state. Also fills self.speech_audio_buffer
        with the padded utterance audio as a side effect."""
        if not chunk:
            return self.is_currently_speaking

        try:
            self.audio_bytes_buffer += chunk

            while len(self.audio_bytes_buffer) >= self.required_window_bytes:
                window_bytes = self.audio_bytes_buffer[:self.required_window_bytes]
                self.audio_bytes_buffer = self.audio_bytes_buffer[self.required_window_bytes:]

                self.pre_speech_buffer.append(window_bytes)
                while sum(len(b) for b in self.pre_speech_buffer) > self.pre_buffer_bytes:
                    self.pre_speech_buffer.popleft()

                audio_int16 = np.frombuffer(window_bytes, dtype=np.int16)
                audio_float32 = audio_int16.astype(np.float32) / 32768.0
                gained = self._apply_soft_gain(audio_float32)
                tensor_audio = torch.from_numpy(gained)

                with torch.no_grad():
                    vad_result = self.vad_iterator(tensor_audio)

                just_seeded = False

                if vad_result is not None:
                    if "start" in vad_result and not self.is_currently_speaking:
                        self.is_currently_speaking = True
                        if not self.speech_audio_buffer:
                            # Truly fresh utterance: seed from pre-buffer.
                            # Pre-buffer already contains this window, so don't
                            # append it again below.
                            self.speech_audio_buffer = b"".join(self.pre_speech_buffer)
                            just_seeded = True
                        # else: resuming after a brief mid-utterance flicker —
                        # keep existing buffer, just fall through and append.
                    elif "end" in vad_result and self.is_currently_speaking:
                        self.is_currently_speaking = False

                if self.is_currently_speaking and not just_seeded:
                    self.speech_audio_buffer += window_bytes

            return self.is_currently_speaking

        except Exception as e:
            print(f"[VAD ERROR] {e}")
            return self.is_currently_speaking

    def pop_utterance(self) -> bytes:
        """Call once a turn is finalized. Returns the padded utterance bytes and clears it."""
        out = self.speech_audio_buffer
        self.speech_audio_buffer = b""
        return out

    def reset(self):
        """Call on new turn / disconnect to fully clear state (incl. Silero's internal RNN state)."""
        self.is_currently_speaking = False
        self.audio_bytes_buffer = b""
        self.pre_speech_buffer.clear()
        self.speech_audio_buffer = b""
        self._recent_samples.clear()
        self.vad_iterator.reset_states()