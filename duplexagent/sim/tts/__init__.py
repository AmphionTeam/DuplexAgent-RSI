"""User-track speech for a live exam.

The default synthesizer is ElevenLabs (``eleven_flash_v2_5``) when ``ELEVENLABS_API_KEY`` is set,
else OpenRouter ``x-ai/grok-voice-tts-1.0``. ``DUPLEXAGENT_TTS=elevenlabs | openrouter`` picks one.
"""

from duplexagent.sim.tts.client import DEFAULT_MODEL, DEFAULT_VOICE, RATE, ElevenLabsTTS, SilenceTTS, TTSClient, TTSUnavailable, Utterance, default_tts
from duplexagent.sim.tts.render import RenderedScenario, render_scenario, utterance_for

__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_VOICE",
    "ElevenLabsTTS",
    "RATE",
    "RenderedScenario",
    "SilenceTTS",
    "TTSClient",
    "TTSUnavailable",
    "Utterance",
    "default_tts",
    "render_scenario",
    "utterance_for",
]
