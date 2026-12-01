"""Speech to text for consultation recordings (Google Web Speech through the SpeechRecognition library).

The free Google endpoint is built for short utterances: a multi-minute consultation sent as one request comes back
truncated, with whole sentences missing. Longer recordings are therefore cut at pauses into pieces of about
12 seconds and transcribed piece by piece. Cuts fall on whole samples: cutting inside a 16-bit sample turns the rest
of the audio into noise.
"""

from __future__ import annotations

import io
from typing import Callable

import numpy as np
import speech_recognition as sr

CHUNK_SECONDS = 12  # target piece length
SEARCH_SECONDS = 4  # look this far either side of the target for the quietest moment
WINDOW_SECONDS = 0.05  # loudness is measured in 50 ms windows


def split_points(samples: np.ndarray, rate: int, *, chunk: float = CHUNK_SECONDS, search: float = SEARCH_SECONDS) -> list[int]:
    """Sample indexes to cut at: the quietest 50 ms window within +/- ``search`` seconds of each piece boundary."""
    total = len(samples)
    if total <= int((chunk + search) * rate):
        return [0, total]
    window = max(1, int(rate * WINDOW_SECONDS))
    usable = total // window * window
    loudness = np.sqrt(np.mean(samples[:usable].reshape(-1, window).astype(np.float64) ** 2, axis=1))
    cuts, target = [0], int(chunk * rate)
    while target < total - 3 * rate:
        low = max(0, int((target - search * rate) // window))
        high = min(int((target + search * rate) // window), len(loudness))
        if high <= low:
            break
        cut = (low + int(np.argmin(loudness[low:high]))) * window + window // 2
        if cut <= cuts[-1]:
            break
        cuts.append(cut)
        target = cut + int(chunk * rate)
    cuts.append(total)
    return cuts


def transcribe(audio_bytes: bytes, *, recognizer: sr.Recognizer | None = None,
               recognize: Callable[[sr.AudioData], str] | None = None) -> str:
    """Transcript of a WAV/FLAC/AIFF recording. Raises ``sr.UnknownValueError`` when no speech is recognised and
    ``sr.RequestError`` when the speech service cannot be reached."""
    recognizer = recognizer or sr.Recognizer()
    with sr.AudioFile(io.BytesIO(audio_bytes)) as source:
        audio = recognizer.record(source)
    recognize = recognize or recognizer.recognize_google
    rate, width = audio.sample_rate, audio.sample_width
    raw = audio.get_raw_data()
    samples = np.frombuffer(audio.get_raw_data(convert_width=2), dtype=np.int16)
    parts = []
    cuts = split_points(samples, rate)
    for start, end in zip(cuts, cuts[1:]):
        piece = sr.AudioData(raw[start * width:end * width], rate, width)
        try:
            text = str(recognize(piece) or "").strip()
        except sr.UnknownValueError:
            continue  # a piece with only silence or noise
        if text:
            parts.append(text)
    if not parts:
        raise sr.UnknownValueError()
    return " ".join(parts)


class TranscriptionService:
    def transcribe(self, audio_bytes: bytes) -> str:
        return transcribe(audio_bytes)
