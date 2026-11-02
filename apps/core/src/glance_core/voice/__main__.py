"""명시적으로 실행할 때만 API를 호출하는 로컬 음성 실험 도구."""

import argparse
import asyncio
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys

from google import genai

from . import AudioPayload, GeminiVoice, VoiceError, VoiceSettings
from .audio import MAX_WAV_BYTES


async def run(args):
    if args.command == "check":
        print(json.dumps({
            "sdk_version": genai.__version__,
            "api_key_configured": bool(os.getenv("GEMINI_API_KEYS", "").strip(", ") or os.getenv("GEMINI_API_KEY", "").strip()),
            "stt_language_hint": os.getenv("GEMINI_STT_LANGUAGE", "").strip() or None,
            "api_called": False,
        }))
        return
    if args.command == "stt":
        with args.wav.open("rb") as source:
            data = source.read(MAX_WAV_BYTES + 1)
        audio = AudioPayload.from_wav(data)
        async with GeminiVoice(VoiceSettings.from_env()) as voice:
            result = await voice.transcribe(audio)
        print(json.dumps(asdict(result), ensure_ascii=False))
    else:
        if args.output.exists():
            raise VoiceError("OUTPUT_EXISTS", "output", "출력 파일이 이미 있습니다. 다른 저장 경로를 지정하세요.")
        async with GeminiVoice(VoiceSettings.from_env()) as voice:
            result = await voice.synthesize(args.text)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("xb") as target:
            target.write(result.data)
        print(json.dumps({
            "output": str(args.output),
            "mime_type": result.mime_type,
            "sample_rate_hz": result.sample_rate_hz,
            "channels": result.channels,
            "duration_ms": result.duration_ms,
        }, ensure_ascii=False))


def main():
    # PowerShell의 파이프에서도 전사·안내 문구를 UTF-8 JSON/텍스트로 출력한다.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Gemini STT/TTS 로컬 단발 실험")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="키 존재 여부·SDK 버전·입력 언어 힌트 확인. API 호출 없음")
    stt = commands.add_parser("stt", help="PCM16 mono WAV 전사")
    stt.add_argument("wav", type=Path)
    tts = commands.add_parser("tts", help="짧은 텍스트를 WAV로 합성")
    tts.add_argument("--text", required=True)
    tts.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except VoiceError as error:
        print(json.dumps({"code": error.code, "stage": error.stage, "message": str(error), "retryable": error.retryable}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, ValueError):
        print("로컬 파일을 읽거나 저장하지 못했습니다. 경로와 파일 형식을 확인하세요.", file=sys.stderr)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
