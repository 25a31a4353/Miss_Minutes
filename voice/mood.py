"""
voice/mood.py - Local, privacy-preserving voice mood estimation.

This is intentionally an approximate interaction signal, not a diagnosis. It uses
local audio energy plus transcript cues to choose a response style such as calm,
positive, energetic, or supportive. Raw audio is never uploaded by this module.
"""

from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass
from typing import Union


@dataclass(frozen=True)
class VoiceMood:
    label: str = "neutral"
    confidence: float = 0.0
    energy: float = 0.0
    rationale: str = "No reliable mood signal detected."


def _audio_energy(audio_data: Union[bytes, bytearray, None]) -> tuple[float, float]:
    """Return normalized RMS energy and zero-crossing rate for PCM/WAV bytes."""
    if not audio_data:
        return 0.0, 0.0
    raw = bytes(audio_data)
    if raw.startswith(b"RIFF") and len(raw) > 44:
        raw = raw[44:]
    usable = len(raw) - (len(raw) % 2)
    if usable < 4:
        return 0.0, 0.0
    try:
        samples = struct.unpack(f"<{usable // 2}h", raw[:usable])
    except struct.error:
        return 0.0, 0.0
    rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
    normalized_rms = min(1.0, rms / 9000.0)
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    zcr = crossings / max(1, len(samples) - 1)
    return normalized_rms, zcr


def estimate_voice_mood(audio_data: Union[bytes, bytearray, None], transcript: str = "") -> VoiceMood:
    """Estimate a response-style mood using only local acoustic/text heuristics."""
    energy, zcr = _audio_energy(audio_data)
    text = (transcript or "").strip().lower()
    positive = ("happy", "great", "awesome", "thank", "thanks", "super", "bagunnava", "bagundi", "nice", "love")
    frustration = ("angry", "annoyed", "frustrated", "stuck", "broken", "why is this", "not working", "chiraku", "kopam", "ibbandi")
    sadness = ("sad", "upset", "tired", "lonely", "bad day", "baadha", "kastam")
    joke = ("joke", "funny", "navvinchu", "navvu", "comedy")

    if any(token in text for token in frustration):
        return VoiceMood("frustrated", 0.82, energy, "frustration cue in transcript")
    if any(token in text for token in sadness):
        return VoiceMood("low", 0.76, energy, "low-mood cue in transcript")
    if any(token in text for token in joke):
        return VoiceMood("playful", 0.9, energy, "humor request in transcript")
    if any(token in text for token in positive):
        return VoiceMood("positive", 0.78, energy, "positive cue in transcript")
    if energy >= 0.35 or zcr >= 0.16:
        return VoiceMood("energetic", 0.62, energy, "higher local speech energy")
    if energy <= 0.08 and text:
        return VoiceMood("calm", 0.55, energy, "low local speech energy")
    return VoiceMood("neutral", 0.45, energy, "weak or mixed signal")
