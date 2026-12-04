"""TTS_FIRST_PHRASE_MIN_CHARS 환경 변수 처리와 턴 적용. 외부 API는 호출하지 않는다."""

import os
import unittest
from unittest import mock

from glance_core.orchestration import voice_turn
from glance_core.orchestration.sessions import SessionStore
from glance_core.orchestration.voice_turn import (
    FIRST_PHRASE_MIN_CHARS_ENV,
    TurnOutcome,
    default_phrase_settings,
    run_fixed_speech_turn,
)
from glance_core.voice import AudioFileResult, AudioPayload, PhraseSettings

LOGGER = voice_turn.logger.name


class EnvCase:
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(FIRST_PHRASE_MIN_CHARS_ENV, None)
        default_phrase_settings.cache_clear()
        self.addCleanup(default_phrase_settings.cache_clear)


class PhraseSettingsEnvTests(EnvCase, unittest.TestCase):
    def read(self, raw):
        os.environ[FIRST_PHRASE_MIN_CHARS_ENV] = raw
        default_phrase_settings.cache_clear()
        return default_phrase_settings()

    def test_unset_keeps_default_settings_without_warning(self):
        with self.assertNoLogs(LOGGER, "WARNING"):
            self.assertEqual(default_phrase_settings(), PhraseSettings())

    def test_valid_and_boundary_values_are_applied(self):
        for raw, expected in (("1", 1), ("10", 10), (" 12 ", 12), ("20", 20), ("119", 119)):
            with self.subTest(raw=raw), self.assertNoLogs(LOGGER, "WARNING"):
                self.assertEqual(self.read(raw), PhraseSettings(first_min_chars=expected))

    def test_blank_values_keep_default_settings_without_warning(self):
        for raw in ("", "   "):
            with self.subTest(raw=raw), self.assertNoLogs(LOGGER, "WARNING"):
                self.assertEqual(self.read(raw), PhraseSettings())

    def test_invalid_values_warn_and_fall_back_to_none(self):
        for raw in ("abc", "10.5", "10자", "nan", "0", "-1", "120", "121", "100000"):
            with self.subTest(raw=raw), self.assertLogs(LOGGER, "WARNING") as logs:
                self.assertEqual(self.read(raw), PhraseSettings())
            self.assertIn(FIRST_PHRASE_MIN_CHARS_ENV, logs.output[0])

    def test_value_is_read_once(self):
        first = self.read("10")
        os.environ[FIRST_PHRASE_MIN_CHARS_ENV] = "30"
        self.assertIs(default_phrase_settings(), first)

    def test_invalid_value_warns_only_once(self):
        with self.assertLogs(LOGGER, "WARNING") as logs:
            self.read("abc")
            default_phrase_settings()
        self.assertEqual(len(logs.output), 1)


class FakeVoice:
    def __init__(self):
        self.texts = []

    async def stream_synthesize(self, text):
        self.texts.append(text)
        payload = AudioPayload(data=bytes(480), sample_rate_hz=24000)
        yield AudioFileResult(
            data=payload.to_wav(), sample_rate_hz=24000, channels=1, sample_count=240
        )


class PhraseSettingsTurnTests(EnvCase, unittest.IsolatedAsyncioTestCase):
    TEXT = "이것은 청자 매병입니다. 고려 시대에 만들어진 작품입니다."

    async def speak(self, **options):
        session = SessionStore().create()
        voice = FakeVoice()

        async def send(_):
            pass

        turn_id = session.start_turn(trigger="fixed_notice")
        outcome = await run_fixed_speech_turn(session, turn_id, self.TEXT, voice, send, send, **options)
        self.assertIs(outcome, TurnOutcome.COMPLETED)
        return voice.texts

    async def test_unset_keeps_one_phrase_below_min_chars(self):
        self.assertEqual(await self.speak(), [self.TEXT])

    async def test_env_value_applies_to_every_session_turn(self):
        os.environ[FIRST_PHRASE_MIN_CHARS_ENV] = "10"
        expected = ["이것은 청자 매병입니다.", "고려 시대에 만들어진 작품입니다."]
        self.assertEqual(await self.speak(), expected)
        self.assertEqual(await self.speak(), expected)

    async def test_explicit_settings_take_precedence(self):
        os.environ[FIRST_PHRASE_MIN_CHARS_ENV] = "10"
        self.assertEqual(await self.speak(phrase_settings=PhraseSettings()), [self.TEXT])


if __name__ == "__main__":
    unittest.main()
