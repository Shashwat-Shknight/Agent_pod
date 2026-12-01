"""Speech to text: long recordings are cut at pauses, on whole samples, and every piece is transcribed."""

import io
import wave

import numpy as np
import pytest
import speech_recognition as sr

from app.services import transcription_service as stt

RATE = 22050  # odd sample-rate * ms products are where a byte-level cut would split a 16-bit sample


def _wav(segments):
    """WAV bytes from (seconds, loud) segments: loud = a 440 Hz tone standing in for speech, else silence."""
    parts = []
    for seconds, loud in segments:
        t = np.arange(int(seconds * RATE)) / RATE
        parts.append((np.sin(2 * np.pi * 440 * t) * 8000 if loud else np.zeros_like(t)).astype(np.int16))
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(np.concatenate(parts).tobytes())
    return buffer.getvalue()


def test_long_recording_is_cut_at_pauses_and_fully_transcribed():
    audio = _wav([(9.7, True), (0.6, False), (10.3, True), (0.6, False), (11.0, True), (0.6, False), (6.0, True)])
    pieces = []

    def recognize(piece):
        samples = np.frombuffer(piece.get_raw_data(), dtype=np.int16)
        assert len(piece.get_raw_data()) % 2 == 0  # whole 16-bit samples only
        assert np.abs(samples[:10]).max() < 9000  # a misaligned cut would read as full-scale noise
        pieces.append(len(samples) / RATE)
        return f"part{len(pieces)}"

    text = stt.transcribe(audio, recognize=recognize)
    assert text == " ".join(f"part{n}" for n in range(1, len(pieces) + 1)) and len(pieces) >= 3
    assert all(piece <= stt.CHUNK_SECONDS + stt.SEARCH_SECONDS + 0.1 for piece in pieces)
    samples = np.frombuffer(audio[44:], dtype=np.int16)
    for cut in stt.split_points(samples, RATE)[1:-1]:
        assert np.abs(samples[max(0, cut - 200):cut + 200]).max() == 0  # every cut lands in a pause


def test_short_recording_is_one_request_and_silent_pieces_are_skipped():
    calls = []
    assert stt.transcribe(_wav([(5, True)]), recognize=lambda piece: calls.append(piece) or "hello") == "hello" and len(calls) == 1

    def recognize(piece):
        if np.abs(np.frombuffer(piece.get_raw_data(), dtype=np.int16)).max() == 0:
            raise sr.UnknownValueError()
        return "speech"
    assert stt.transcribe(_wav([(12, False), (1, False), (8, True)]), recognize=recognize) == "speech"
    with pytest.raises(sr.UnknownValueError):
        stt.transcribe(_wav([(20, False)]), recognize=recognize)
