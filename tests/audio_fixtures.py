"""Tiny valid PCM WAV fixtures for tests at the HTTP upload boundary."""
import io
import struct
import wave


def wav_bytes(sample=1):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(struct.pack("<h", sample) * 24)
    return buffer.getvalue()

