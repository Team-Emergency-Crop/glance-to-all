"""실제 SDK의 SSE 파싱, 첫 WAV 전달, 취소와 부분 출력 후 재시도 금지를 확인한다."""

import asyncio
import base64
from contextlib import aclosing
import json
import unittest
from unittest.mock import patch

from google import genai
from google.genai import types
import httpx

from glance_core.voice import GeminiVoice, VoiceError, VoiceSettings
from glance_core.voice.audio import read_pcm16_wav


def audio(pcm, **metadata):
    return {"event_type": "step.delta", "index": 0, "delta": {
        "type": "audio", "mime_type": "audio/l16", "sample_rate": 24000,
        "channels": 1, "data": base64.b64encode(pcm).decode(), **metadata,
    }}


COMPLETED = {"event_type": "interaction.completed", "interaction": {"id": "stream-test", "status": "completed"}}
LIMIT = {"event_type": "error", "error": {"code": "RESOURCE_EXHAUSTED", "message": "private-provider-detail"}}


class Events(httpx.AsyncByteStream):
    def __init__(self, events, *, pause_at=None):
        self.events = events
        self.pause_at = pause_at
        self.paused = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        for index, event in enumerate(self.events):
            if index == self.pause_at:
                self.paused.set()
                await self.release.wait()
            yield f"data: {json.dumps(event)}\n\n".encode()

    async def aclose(self):
        self.closed = True


class StreamingVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.responses = []

        async def handle(request):
            self.requests.append(json.loads(request.content))
            response = self.responses.pop(0)
            if isinstance(response, int):
                return httpx.Response(response, json={"error": {"code": response, "message": "private-provider-detail"}})
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=response)

        clients = [genai.Client(vertexai=False, api_key=f"test-key-{i}", http_options=types.HttpOptions(
            base_url="https://stream-test.invalid/v1beta",
            httpx_async_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        )) for i in range(2)]
        self.voice = GeminiVoice(VoiceSettings(api_keys=("test-key-0", "test-key-1")), clients=clients)
        self.addAsyncCleanup(self.voice.aclose)

    async def collect(self):
        async with aclosing(self.voice.stream_synthesize("스트리밍 시험입니다.")) as stream:
            return [chunk async for chunk in stream]

    async def test_first_wav_is_available_before_provider_completion_and_pcm_is_preserved(self):
        pcm = b"\x01\x00\xff\x7f" * 12000 + b"\x03\x00"
        events = Events([audio(pcm[:7]), audio(pcm[7:48000]), audio(pcm[48000:]), COMPLETED], pause_at=2)
        self.responses = [events]
        async with aclosing(self.voice.stream_synthesize("먼저 재생하세요.")) as stream:
            first = await asyncio.wait_for(anext(stream), 2)
            self.assertEqual(first.duration_ms, 250)
            self.assertFalse(events.closed)
            pending = asyncio.create_task(anext(stream))
            await asyncio.wait_for(events.paused.wait(), 2)
            self.assertFalse(pending.done())
            events.release.set()
            second = await asyncio.wait_for(pending, 2)
            with self.assertRaises(StopAsyncIteration):
                await anext(stream)
        restored = b"".join(read_pcm16_wav(chunk.data, stage="tts")[0] for chunk in (first, second))
        self.assertEqual(restored, pcm)
        self.assertTrue(events.closed)
        self.assertEqual(self.requests[0]["response_format"], {"type": "audio", "mime_type": "audio/l16", "sample_rate": 24000})
        self.assertTrue(self.requests[0]["stream"])
        self.assertFalse(self.requests[0]["store"])

    async def test_only_first_wav_is_short_and_later_wavs_stay_one_second(self):
        self.responses = [Events([audio(bytes(12000 + 48000 * 2 + 100)), COMPLETED])]
        self.assertEqual([chunk.duration_ms for chunk in await self.collect()], [250, 1000, 1000, 100 / 48])

    async def test_cancel_waiting_for_next_chunk_closes_http_stream(self):
        events = Events([audio(bytes(48000)), COMPLETED], pause_at=1)
        self.responses = [events]
        async with aclosing(self.voice.stream_synthesize("취소 시험")) as stream:
            await anext(stream)
            pending = asyncio.create_task(anext(stream))
            await asyncio.wait_for(events.paused.wait(), 2)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertTrue(events.closed)
        self.assertEqual(len(self.requests), 1)

    async def test_rate_limit_switches_key_before_audio_but_never_after_emitting(self):
        self.responses = [429, Events([audio(b"\x00\x00"), COMPLETED])]
        self.assertEqual(len(await self.collect()), 1)
        self.assertEqual(len(self.requests), 2)
        self.voice._slots[0].cooldown_until = 0
        self.requests.clear()
        partial = Events([audio(bytes(48000)), LIMIT])
        self.responses = [partial]
        async with aclosing(self.voice.stream_synthesize("중복 낭독 금지")) as stream:
            await anext(stream)
            with self.assertRaises(VoiceError) as raised:
                await anext(stream)
        self.assertEqual(raised.exception.code, "RATE_LIMIT")
        self.assertNotIn("private-provider-detail", str(raised.exception))
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(partial.closed)

    async def test_invalid_format_encoding_truncation_empty_and_oversize_are_rejected(self):
        cases = [
            ([audio(b"xx", sample_rate=16000), COMPLETED], "AUDIO_FORMAT_MISMATCH"),
            ([audio(b"xx", channels=2), COMPLETED], "AUDIO_FORMAT_MISMATCH"),
            ([audio(b"xx", mime_type="audio/wav"), COMPLETED], "AUDIO_FORMAT_MISMATCH"),
            ([audio(b"xx", data="invalid!"), COMPLETED], "AUDIO_FORMAT_MISMATCH"),
            ([audio(b"x"), COMPLETED], "PROVIDER_RESPONSE_INVALID"),
            ([audio(b"xx")], "PROVIDER_RESPONSE_INVALID"),
            ([COMPLETED], "PROVIDER_RESPONSE_INVALID"),
        ]
        for payload, code in cases:
            with self.subTest(code=code, payload=payload):
                events = Events(payload)
                self.responses = [events]
                with self.assertRaises(VoiceError) as raised:
                    await self.collect()
                self.assertEqual(raised.exception.code, code)
                self.assertTrue(events.closed)
        self.responses = [Events([audio(bytes(34)), COMPLETED])]
        with patch("glance_core.voice.gemini.MAX_OUTPUT_BYTES", 32), self.assertRaises(VoiceError) as raised:
            await self.collect()
        self.assertEqual(raised.exception.code, "AUDIO_TOO_LARGE")

    async def test_timeout_closes_stream_and_invalid_text_never_calls_provider(self):
        events = Events([COMPLETED], pause_at=0)
        self.responses = [events]
        self.voice.settings = VoiceSettings(api_key="test-key", timeout_seconds=0.5)
        with self.assertRaises(VoiceError) as raised:
            await self.collect()
        self.assertEqual(raised.exception.code, "TTS_TIMEOUT")
        self.assertTrue(events.closed)
        for text in (None, " ", "x" * 1001):
            async with aclosing(self.voice.stream_synthesize(text)) as stream:
                with self.assertRaises(VoiceError) as raised:
                    await anext(stream)
                self.assertEqual(raised.exception.code, "INVALID_TEXT")
        self.assertEqual(len(self.requests), 1)
