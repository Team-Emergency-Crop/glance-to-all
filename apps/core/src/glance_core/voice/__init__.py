"""Core 내부에서 호출하는 Gemini 음성 어댑터."""

from .audio import AudioFileResult, AudioPayload, TranscriptResult, VoiceError
from .config import VoiceSettings
from .gemini import GeminiVoice
from .phrases import PhraseSettings, PhraseSplitter, iter_phrases
from .pipeline import SynthesizedPhrase, iter_speech, iter_streamed_speech

__all__ = [
    "AudioFileResult", "AudioPayload", "GeminiVoice", "TranscriptResult", "VoiceError", "VoiceSettings",
    "PhraseSettings", "PhraseSplitter", "iter_phrases",
    "SynthesizedPhrase", "iter_speech", "iter_streamed_speech",
]
