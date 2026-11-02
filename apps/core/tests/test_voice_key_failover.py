"""Gemini API 키 풀 전환 검증. 가짜 HTTP 전송만 사용하며 실제 API·키는 필요 없다."""

import base64
import os
import unittest
from unittest.mock import patch

from google import genai
from google.genai import types
import httpx

from glance_core.voice import AudioPayload, GeminiVoice, VoiceError, VoiceSettings
from test_voice import response_with, wav_bytes


KEYS = ("secret-key-one", "secret-key-two", "secret-key-three")


class KeyFailoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.limited = set()
        self.status = 403
        self.now = 1000.0
        self.tts_reply = None
        self.audio = AudioPayload.from_wav(wav_bytes())

    def make_client(self, key):
        async def handle(request):
            self.calls.append(key)
            if key in self.limited:
                return httpx.Response(429, json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": f"quota {key}"}})
            if self.tts_reply is not None:
                return httpx.Response(200, json=self.tts_reply)
            return httpx.Response(200, json=response_with({"type": "text", "text": f"ok {key}"}))

        return genai.Client(
            vertexai=False,
            api_key=key,
            http_options=types.HttpOptions(
                base_url="https://voice-test.invalid/v1beta",
                httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def voice(self, keys=KEYS, cooldown=60):
        settings = VoiceSettings(api_keys=tuple(keys), key_cooldown_seconds=cooldown)
        voice = GeminiVoice(settings, clients=[self.make_client(key) for key in settings.api_keys], clock=lambda: self.now)
        self.addAsyncCleanup(voice.aclose)
        return voice

    async def test_first_key_limited_falls_back_to_second(self):
        self.limited = {KEYS[0]}
        result = await self.voice().transcribe(self.audio)
        self.assertEqual(result.text, f"ok {KEYS[1]}")
        self.assertEqual(self.calls, [KEYS[0], KEYS[1]])

    async def test_tts_also_fails_over(self):
        self.limited = {KEYS[0]}
        data = wav_bytes()
        self.tts_reply = response_with({"type": "audio", "mime_type": "audio/wav", "data": base64.b64encode(data).decode()})
        result = await self.voice().synthesize("안녕하세요")
        self.assertEqual(result.data, data)
        self.assertEqual(self.calls, [KEYS[0], KEYS[1]])

    async def test_all_keys_limited_raises_rate_limit_without_leaking_keys(self):
        self.limited = set(KEYS)
        with self.assertRaises(VoiceError) as raised:
            await self.voice().transcribe(self.audio)
        self.assertEqual(raised.exception.code, "RATE_LIMIT")
        self.assertEqual(self.calls, list(KEYS))
        for key in KEYS:
            self.assertNotIn(key, str(raised.exception))
            self.assertNotIn(key, repr(raised.exception))

    async def test_cooled_down_key_is_skipped_until_cooldown_ends(self):
        voice = self.voice(KEYS[:2])
        self.limited = {KEYS[0]}
        await voice.transcribe(self.audio)
        self.calls.clear()
        self.limited = set()
        await voice.transcribe(self.audio)
        self.assertEqual(self.calls, [KEYS[1]])
        self.calls.clear()
        # 쿨다운이 끝나면 #1이 다시 후보가 된다: #2가 한도일 때 #1로 넘어간다.
        self.now += 61
        self.limited = {KEYS[1]}
        result = await voice.transcribe(self.audio)
        self.assertEqual(result.text, f"ok {KEYS[0]}")
        self.assertEqual(self.calls, [KEYS[1], KEYS[0]])

    async def test_cooling_key_is_not_called_even_if_it_would_succeed(self):
        voice = self.voice(KEYS[:2])
        self.limited = {KEYS[0]}
        await voice.transcribe(self.audio)
        self.calls.clear()
        self.limited = {KEYS[1]}  # #1은 쿨다운 중이라 호출되지 않아야 한다.
        with self.assertRaises(VoiceError) as raised:
            await voice.transcribe(self.audio)
        self.assertEqual(raised.exception.code, "RATE_LIMIT")
        self.assertEqual(self.calls, [KEYS[1]])

    async def test_non_rate_limit_error_does_not_switch_keys(self):
        async def handle(request):
            self.calls.append(request.headers["x-goog-api-key"])
            return httpx.Response(403, json={"error": {"code": 403, "message": "denied"}})

        clients = [genai.Client(vertexai=False, api_key=key, http_options=types.HttpOptions(
            base_url="https://voice-test.invalid/v1beta",
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
            retry_options=types.HttpRetryOptions(attempts=1))) for key in KEYS[:2]]
        voice = GeminiVoice(VoiceSettings(api_keys=KEYS[:2]), clients=clients)
        self.addAsyncCleanup(voice.aclose)
        with self.assertRaises(VoiceError) as raised:
            await voice.transcribe(self.audio)
        self.assertEqual(raised.exception.code, "API_ACCESS_DENIED")
        self.assertEqual(len(self.calls), 1)

    async def test_key_values_never_appear_in_logs_or_repr(self):
        self.limited = {KEYS[0]}
        voice = self.voice()
        with self.assertLogs("glance_core.voice.gemini", level="INFO") as logs:
            await voice.transcribe(self.audio)
        output = "\n".join(logs.output)
        self.assertIn("#2", output)
        for key in KEYS:
            self.assertNotIn(key, output)
            self.assertNotIn(key, repr(voice.settings))
            self.assertNotIn(key, repr(voice._slots))

    async def test_single_gemini_api_key_still_works(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": KEYS[0]}, clear=True):
            settings = VoiceSettings.from_env()
        self.assertEqual(settings.api_keys, (KEYS[0],))
        voice = GeminiVoice(settings, clients=[self.make_client(KEYS[0])])
        self.addAsyncCleanup(voice.aclose)
        self.assertEqual((await voice.transcribe(self.audio)).text, f"ok {KEYS[0]}")

    async def test_single_limited_key_cools_down_then_recovers(self):
        self.limited = {KEYS[0]}
        voice = self.voice(KEYS[:1])
        for _ in range(2):
            with self.assertRaises(VoiceError) as raised:
                await voice.transcribe(self.audio)
            self.assertEqual(raised.exception.code, "RATE_LIMIT")
        self.assertEqual(len(self.calls), 1)
        self.limited = set()
        self.now += 61
        self.assertEqual((await voice.transcribe(self.audio)).text, f"ok {KEYS[0]}")


class KeyConfigTests(unittest.TestCase):
    def test_keys_list_takes_priority_and_is_trimmed(self):
        env = {"GEMINI_API_KEY": "single", "GEMINI_API_KEYS": " a , b,,a ,c"}
        with patch.dict(os.environ, env, clear=True):
            settings = VoiceSettings.from_env()
        self.assertEqual(settings.api_keys, ("a", "b", "c"))
        self.assertEqual(settings.key_cooldown_seconds, 60)

    def test_blank_keys_list_falls_back_to_single_key(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "single", "GEMINI_API_KEYS": " , "}, clear=True):
            self.assertEqual(VoiceSettings.from_env().api_keys, ("single",))

    def test_no_keys_is_not_configured_and_cooldown_validated(self):
        with patch.dict(os.environ, {"GEMINI_API_KEYS": " , "}, clear=True), self.assertRaises(VoiceError) as raised:
            VoiceSettings.from_env()
        self.assertEqual(raised.exception.code, "VOICE_NOT_CONFIGURED")
        for value in ["nan", "-1", "x", "99999"]:
            with self.subTest(value=value), patch.dict(os.environ, {"GEMINI_API_KEY": "k", "VOICE_KEY_COOLDOWN_SECONDS": value}, clear=True), self.assertRaises(VoiceError):
                VoiceSettings.from_env()


if __name__ == "__main__":
    unittest.main()
