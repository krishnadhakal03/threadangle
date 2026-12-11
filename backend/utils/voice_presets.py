"""Voice-style presets for the video form (issue #152).

A voice-style preset resolves to a concrete, free Edge TTS voice plus
delivery settings, instead of making the user pick a raw voice ID.

* Why ``en-US-RogerNeural``: a real Microsoft Edge neural voice (male,
  News category, personality "Lively", American accent). It is distinct
  from the chain default ``en-US-GuyNeural`` ("Passion"), so picking the
  preset audibly changes the voice while staying free.
* There is deliberately NO "Miles" / ``avocado_v2:miles`` voice: it does
  not exist in this repo, and inventing one would be fabrication.
* ``edge_rate`` is a recorded *setting* passed to Edge, not a guarantee.
  The actual pace is measured at render time and recorded with the
  actual provider/voice; do not claim the WPM band is met until it has
  been measured with Edge actually delivering the audio.
"""
from __future__ import annotations

from typing import Optional

AVAILABILITY_NOTE = (
    "Edge TTS is free (no credits). Where Edge is unreachable the free "
    "chain falls back (gTTS) and the actual provider/voice/pace are "
    "recorded — the preset voice is never silently swapped or claimed."
)

VOICE_PRESETS: dict[str, dict] = {
    "american_sports_broadcast": {
        "label": "American sports-broadcast",
        "description": (
            "Energetic, American accent, human-sounding sports-broadcast "
            "delivery; 150–165 WPM, ~0.65s beat pauses."
        ),
        "provider": "edge_tts",
        "edge_voice": "en-US-RogerNeural",
        "edge_rate": "+8%",
        "narration_wpm": [150, 165],
        "beat_pause_s": 0.65,
        "paid": False,
        "availability_note": AVAILABILITY_NOTE,
    },
}


def list_voice_presets() -> list[dict]:
    """Presets in display order."""
    return [{"key": k, **v} for k, v in VOICE_PRESETS.items()]


def resolve_voice_preset(key: Optional[str]) -> dict:
    """Return the preset dict (with ``key``). Unknown -> ValueError."""
    name = str(key or "").strip().lower().replace("-", "_")
    if name not in VOICE_PRESETS:
        raise ValueError(
            f"unknown voice preset {key!r}; choose one of "
            f"{', '.join(VOICE_PRESETS)}"
        )
    return {"key": name, **VOICE_PRESETS[name]}
