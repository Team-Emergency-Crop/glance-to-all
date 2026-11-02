# /// script
# requires-python = ">=3.11"
# dependencies = ["openai==3.24.0", "tqdm==4.67.3", "tiktoken==0.13.0"]
# ///
"""
청크를 검증하고 OpenAI 임베딩을 생성하여 벡터·체크포인트·보고서를 저장합니다.

프로젝트 루트에서 uv run --env-file pipelines/knowledge-index/.env --script
pipelines/knowledge-index/rag-embedding.py 로 실행합니다.
Qdrant 생성·적재와 작품 ID 매핑은 별도 단계이며 여기서는 수행하지 않습니다.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from tqdm import tqdm

# ---------------------------------------------------------------------------
# 1. 공통 설정: 기존 JSON·해시·파일 저장과 동일한 토큰 계산 규칙을 재사용합니다.
# ---------------------------------------------------------------------------
SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[2]
ARTIFACTS = ROOT / "data/artifacts/knowledge-index"
EMBEDDING_VERSION = "rag-embedding-v1"
MODEL = "text-embedding-3-small"
API_BASE_URL = "https://api.openai.com/v1"


def load_chunking_helpers():
    """dataclass 모듈을 등록해 함수만 가져오며 전처리·청킹 main은 실행하지 않습니다."""
    spec = importlib.util.spec_from_file_location(
        "gta_embedding_chunking", SCRIPT.with_name("rag-chunking.py")
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("같은 디렉토리에 rag-chunking.py가 필요합니다.")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


chunking = load_chunking_helpers()
common = chunking.preprocessing
require = common.require
sha256 = common.sha256


@dataclass(frozen=True)
class EmbeddingSettings:
    """
    벡터 재사용을 결정하는 설정입니다. 버전 표기는 청킹 보고서에서 이어받습니다.
    """

    embedding_model: str = MODEL
    embedding_model_version: str | None = None
    dimensions: int = 1536
    provider: str = "openai"
    api_base_url: str = API_BASE_URL
    encoding_format: str = "float"

    def validate(self) -> None:
        """현재 파이프라인은 small 모델과 그 기본 차원 이하만 지원합니다."""
        require(self.embedding_model == MODEL, f"지원 모델은 {MODEL}입니다.")
        require(
            type(self.dimensions) is int and 1 <= self.dimensions <= 1536,
            "dimensions는 1~1536 사이의 정수여야 합니다.",
        )
        common.string(
            self.embedding_model_version, "embedding_model_version", nullable=True
        )
        require(
            self.provider == "openai"
            and self.api_base_url == API_BASE_URL
            and self.encoding_format == "float",
            "OpenAI 공식 API와 float 벡터만 지원합니다.",
        )


def render_json(value: object) -> str:
    """파일마다 같은 UTF-8 JSON 규칙을 사용하고 비표준 숫자를 허용하지 않습니다."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


# ---------------------------------------------------------------------------
# 2. 입력 검증: 청킹 보고서·해시·실제 토큰 수를 확인한 후에만 API를 호출합니다.
# ---------------------------------------------------------------------------
def read_chunks(raw: bytes, *, counter, max_tokens: int, progress: bool) -> list[dict]:
    """품질 플래그와 E2E 여부는 필터링하지 않고 완료·색인 가능 상태를 확인합니다."""
    lines, chunks, seen = raw.splitlines(), [], set()
    require(bool(lines), "청크 입력이 비어 있습니다.")
    for number, line in enumerate(
        tqdm(lines, desc="임베딩 입력 검증", unit="청크", disable=not progress), 1
    ):
        try:
            chunk = common.strict_json(line.decode("utf-8"))
            require(isinstance(chunk, dict), "청크는 JSON 객체여야 합니다.")
            require(chunk.get("schema_version") == "gta-chunk-v1", "청크 스키마 오류")
            for field in ("chunk_id", "parent_doc_id", "text", "embedding_text"):
                common.string(chunk.get(field), field)
            require(chunk["chunk_id"] not in seen, "중복 chunk_id입니다.")
            for field in ("text", "embedding_text"):
                require(
                    chunk.get(field + "_hash") == sha256(chunk[field]),
                    f"{field}_hash가 실제 문자열과 다릅니다.",
                )
            require(isinstance(chunk.get("metadata"), dict), "metadata가 없습니다.")
            provenance = chunk.get("provenance")
            require(isinstance(provenance, dict), "provenance가 없습니다.")
            require(
                provenance.get("preprocessing_status") == "completed"
                and provenance.get("indexable") is True,
                "정제 완료·indexable=true인 청크만 임베딩할 수 있습니다.",
            )
            count = counter.count(chunk["embedding_text"])
            require(
                type(chunk.get("embedding_token_count")) is int
                and count == chunk["embedding_token_count"],
                "저장된 토큰 수와 재계산한 토큰 수가 다릅니다.",
            )
            require(0 < count <= max_tokens, "청킹·모델 입력 한도를 초과했습니다.")
            seen.add(chunk["chunk_id"])
            chunks.append(chunk)
        except (ValueError, UnicodeError) as error:
            # 입력 문자열이나 API 키가 오류 메시지에 포함되지 않도록 필드 수준으로 보고합니다.
            raise ValueError(f"청크 입력 {number}행: {error}") from None
    return chunks


def read_chunking_report(raw: bytes, chunks_raw: bytes, model: str) -> dict:
    """모델·길이 설정이 청크 파일과 같은 실행에서 나왔는지 파일 해시로 연결합니다."""
    report = common.strict_json(raw.decode("utf-8"))
    require(isinstance(report, dict), "청킹 보고서는 JSON 객체여야 합니다.")
    require(report.get("status") == "completed", "청킹이 완료되지 않았습니다.")
    require(
        isinstance(report.get("output"), dict)
        and report["output"].get("sha256") == sha256(chunks_raw),
        "청킹 보고서의 출력 해시가 입력 청크 파일과 다릅니다.",
    )
    settings = report.get("settings")
    require(isinstance(settings, dict), "청킹 settings가 없습니다.")
    require(settings.get("embedding_model") == model, "청킹과 임베딩 모델이 다릅니다.")
    require(
        type(settings.get("max_tokens")) is int
        and type(settings.get("model_max_tokens")) is int
        and 0 < settings["max_tokens"] <= settings["model_max_tokens"] <= 8192,
        "청킹 보고서의 입력 한도가 유효하지 않습니다.",
    )
    require(
        isinstance(report.get("tokenizer"), dict)
        and report["tokenizer"].get("backend") == "tiktoken"
        and report["tokenizer"].get("encoding_name") == "cl100k_base",
        "tiktoken/cl100k_base 청킹 결과가 필요합니다.",
    )
    require(isinstance(report.get("summary"), dict), "청킹 summary가 없습니다.")
    return report


# ---------------------------------------------------------------------------
# 3. 배치·응답 검증: 입력 개수와 합계 토큰을 제한하고 응답 index로 순서를 복원합니다.
# ---------------------------------------------------------------------------
def build_batches(
    chunks: list[dict], batch_size: int, token_limit: int
) -> list[list[dict]]:
    """호출자가 중복 해시를 제거한 입력을 주며 단일 입력도 배치 예산 안에 있어야 합니다."""
    require(1 <= batch_size <= 2048, "batch-size는 1~2048이어야 합니다.")
    require(1 <= token_limit <= 300000, "batch-max-tokens는 1~300000이어야 합니다.")
    batches, current, tokens = [], [], 0
    for chunk in chunks:
        count = chunk["embedding_token_count"]
        require(count <= token_limit, "한 청크가 batch-max-tokens를 초과합니다.")
        if current and (len(current) >= batch_size or tokens + count > token_limit):
            batches.append(current)
            current, tokens = [], 0
        current.append(chunk)
        tokens += count
    if current:
        batches.append(current)
    return batches


def validate_vector(value: object, dimensions: int) -> list[float]:
    """
    차원·유한 숫자·영벡터 여부를 검사해 잘못된 응답이나 캐시를 거부합니다.
    """
    require(isinstance(value, list) and len(value) == dimensions, "벡터 차원 오류")
    require(
        all(type(item) in (int, float) for item in value), "벡터에는 숫자만 허용합니다."
    )
    try:
        converted = [float(item) for item in value]
    except OverflowError:
        raise ValueError("벡터 숫자가 float 범위를 벗어났습니다.") from None
    require(
        all(math.isfinite(item) for item in converted),
        "벡터에 NaN/Infinity가 있습니다.",
    )
    require(any(item != 0 for item in converted), "영벡터는 저장하지 않습니다.")
    return converted


def validate_usage(value: object) -> dict:
    """
    응답으로 확인한 사용량만 기록합니다.
    과금 명세를 재현하는 값은 아닙니다.
    """
    require(isinstance(value, dict), "usage 객체가 없습니다.")
    require(
        all(
            type(value.get(k)) is int and value[k] >= 0
            for k in ("prompt_tokens", "total_tokens")
        ),
        "usage의 토큰 수가 유효하지 않습니다.",
    )
    require(value["total_tokens"] >= value["prompt_tokens"], "usage 합계 오류")
    return {key: value[key] for key in ("prompt_tokens", "total_tokens")}


def validate_response(response: object, count: int, settings: EmbeddingSettings):
    """
    응답 배열 순서를 신뢰하지 않고 누락·중복·범위 밖 index를 모두 거부합니다.
    """
    require(isinstance(response, dict), "API 응답 형식 오류")
    require(response.get("model") == settings.embedding_model, "API 응답 모델 불일치")
    data = response.get("data")
    require(isinstance(data, list) and len(data) == count, "API 벡터 수 불일치")
    vectors = {}
    for entry in data:
        require(isinstance(entry, dict), "API 벡터 항목 형식 오류")
        index = entry.get("index")
        require(
            type(index) is int and 0 <= index < count and index not in vectors,
            "API 응답 index가 중복되거나 범위를 벗어났습니다.",
        )
        vectors[index] = validate_vector(entry.get("embedding"), settings.dimensions)
    return [vectors[i] for i in range(count)], validate_usage(response.get("usage"))


class EmbeddingClient(Protocol):
    """
    테스트에서는 외부 통신이 없는 대역을 주입합니다.
    """
    def create(self, texts: list[str], settings: EmbeddingSettings) -> dict:
        """
        입력별 벡터와 모델·사용량을 반환합니다.
        """
        ...


def format_api_error(error: Exception, *, api_key: str) -> str:
    """
    거부 사유와 요청 ID를 남기되 키·Bearer 토큰·제어 문자는 로그에서 제거합니다.
    """
    body = getattr(error, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    if not isinstance(body, dict):
        body = {}

    def redact(value: object) -> str | None:
        """마스킹 후 길이를 제한하여 잘린 키나 SDK의 부분 마스킹 키도 노출하지 않습니다."""
        if not isinstance(value, (str, int)):
            return None
        text = str(value)
        if api_key:
            text = text.replace(api_key, "[REDACTED]")
        text = re.sub(r"\bsk-[A-Za-z0-9_.*-]+", "[REDACTED]", text)
        text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", text)
        return " ".join(text.split())[:1200]

    details = {
        "message": body.get("message") or getattr(error, "message", None) or str(error),
        "code": body.get("code") or getattr(error, "code", None),
        "type": body.get("type") or getattr(error, "type", None),
        "param": body.get("param") or getattr(error, "param", None),
        "request_id": getattr(error, "request_id", None),
    }
    safe_details = {
        name: safe for name, value in details.items() if (safe := redact(value))
    }
    status = getattr(error, "status_code", None)
    return f"OpenAI {type(error).__name__} (HTTP {status or 'N/A'}); " + json.dumps(
        safe_details, ensure_ascii=False
    )


class OpenAIEmbeddingClient:
    """
    SDK의 재시도만 사용하여 타임아웃·연결 오류·일시적 HTTP 오류를 처리합니다.
    """

    def __init__(self, *, timeout: float, max_retries: int):
        import openai

        key = os.environ.get("OPENAI_API_KEY", "").strip()
        require(
            bool(key),
            "OPENAI_API_KEY가 없습니다. uv run --env-file로 .env를 전달하세요.",
        )
        self._api_key = key
        self.api_error = openai.APIError
        self.client = openai.OpenAI(
            api_key=key,
            base_url=API_BASE_URL,
            timeout=timeout,
            max_retries=max_retries,
        )

    def create(self, texts: list[str], settings: EmbeddingSettings) -> dict:
        """
        상세 오류는 키를 마스킹한 뒤 전달하며 요청 헤더·원본 응답 객체는 기록하지 않습니다.
        """
        try:
            response = self.client.embeddings.create(
                input=texts,
                model=settings.embedding_model,
                dimensions=settings.dimensions,
                encoding_format="float",
            )
        except self.api_error as error:
            raise RuntimeError(format_api_error(error, api_key=self._api_key)) from None
        return response.model_dump()

    def close(self) -> None:
        """실제 SDK 클라이언트의 연결 자원을 정리합니다."""
        self.client.close()


# ---------------------------------------------------------------------------
# 4. 체크포인트: 모델 설정과 입력 해시로 재사용하며 성공 배치마다 원자 교체합니다.
# ---------------------------------------------------------------------------
def empty_checkpoint(settings: EmbeddingSettings) -> dict:
    """청크 ID와 독립적인 벡터 캐시로 같은 본문에 대한 중복 API 호출을 줄입니다."""
    return {
        "schema_version": "gta-embedding-checkpoint-v1",
        "embedding_version": EMBEDDING_VERSION,
        "settings": asdict(settings),
        "vectors": {},
        "confirmed_usage": {"prompt_tokens": 0, "total_tokens": 0},
    }


def load_checkpoint(path: Path, settings: EmbeddingSettings) -> dict:
    """불완전한 파일이나 다른 모델·차원·버전의 캐시를 조용히 재사용하지 않습니다."""
    cache = common.strict_json(path.read_text(encoding="utf-8"))
    require(isinstance(cache, dict), "체크포인트 형식 오류")
    require(
        cache.get("schema_version") == "gta-embedding-checkpoint-v1"
        and cache.get("embedding_version") == EMBEDDING_VERSION,
        "지원하지 않는 체크포인트 버전입니다.",
    )
    require(
        cache.get("settings") == asdict(settings), "체크포인트 모델 설정이 다릅니다."
    )
    require(isinstance(cache.get("vectors"), dict), "체크포인트 vectors 형식 오류")
    for digest, vector in cache["vectors"].items():
        require(
            re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "캐시 입력 해시 오류"
        )
        validate_vector(vector, settings.dimensions)
    validate_usage(cache.get("confirmed_usage"))
    return cache


def save_checkpoint(path: Path, checkpoint: dict, *, overwrite: bool) -> None:
    """append 대신 전체 JSON을 임시 파일에 완성한 뒤 교체해 잘린 마지막 행을 방지합니다."""
    common.write_outputs([(path, render_json(checkpoint))], overwrite=overwrite)


# ---------------------------------------------------------------------------
# 5. 실행·결과 보고: 전체 성공 후에만 최종 JSONL을 게시하고 실패한 청크를 구분합니다.
# ---------------------------------------------------------------------------
def validate_paths(args: argparse.Namespace) -> None:
    """기존 입력·코드·환경 파일을 보호하고 재개와 새 생성의 의미를 분리합니다."""
    inputs = [args.input.resolve(), args.chunking_report.resolve()]
    destinations = [
        args.output.resolve(),
        args.report.resolve(),
        args.checkpoint.resolve(),
    ]
    require(len(set(inputs + destinations)) == 5, "입력·출력 경로가 겹칩니다.")
    for path, suffix in zip(destinations, (".jsonl", ".json", ".json"), strict=True):
        require(path.suffix == suffix, f"출력 확장자는 {suffix}여야 합니다.")
        require(
            not path.is_relative_to(ROOT / "data/raw"),
            "data/raw에는 출력하지 않습니다.",
        )
        require(not path.exists() or path.is_file(), "출력 경로가 파일이 아닙니다.")
        for source in inputs:
            require(
                not (path.exists() and source.exists() and path.samefile(source)),
                "출력 경로가 입력 파일의 하드링크입니다.",
            )
    require(
        not (args.resume and args.overwrite),
        "--resume과 --overwrite는 함께 쓸 수 없습니다.",
    )
    if args.resume:
        require(args.checkpoint.is_file(), "재개할 체크포인트가 없습니다.")
    elif not args.dry_run and not args.overwrite:
        require(
            not any(path.exists() for path in destinations),
            "기존 산출물이 있습니다. 재사용은 --resume, 새 생성은 --overwrite를 사용하세요.",
        )


def embedding_record(
    chunk: dict, vector: list[float], settings: EmbeddingSettings
) -> dict:
    """원본 본문·메타데이터는 chunks.jsonl에 남기고 벡터 연결 정보만 저장합니다."""
    return {
        "schema_version": "gta-embedding-v1",
        "embedding_version": EMBEDDING_VERSION,
        "chunk_id": chunk["chunk_id"],
        "embedding_text_hash": chunk["embedding_text_hash"],
        "embedding_model": settings.embedding_model,
        "embedding_model_version": settings.embedding_model_version,
        "dimensions": settings.dimensions,
        "embedding": vector,
    }


def run(
    args: argparse.Namespace, *, counter=None, client: EmbeddingClient | None = None
) -> int:
    """counter/client 주입은 테스트용이며 실제 실행에서는 tiktoken과 OpenAI SDK를 사용합니다."""
    if args.chunking_report is None:
        args.chunking_report = args.input.with_name("chunking-report.json")
    validate_paths(args)
    require(
        math.isfinite(args.timeout) and args.timeout > 0, "timeout은 양수여야 합니다."
    )
    require(0 <= args.max_retries <= 10, "max-retries는 0~10이어야 합니다.")
    chunks, batches, cache = [], [], None
    completed_hashes, reused_hashes, failed_hashes = set(), set(), set()
    active_batch = []
    owned_client = None
    report_initialized = False
    persisted_usage = None
    report = {
        "embedding_version": EMBEDDING_VERSION,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "failed",
        "errors": [],
        "output_published": False,
        "request_settings": {
            "batch_size": args.batch_size,
            "batch_max_tokens": args.batch_max_tokens,
            "timeout_seconds": args.timeout,
            "max_retries": args.max_retries,
        },
        "confirmed_usage_this_run": {"prompt_tokens": 0, "total_tokens": 0},
        "validated_api_batches_this_run": 0,
    }
    exit_code = 2
    try:
        raw, report_raw = args.input.read_bytes(), args.chunking_report.read_bytes()
        report["input"] = {
            "path": str(args.input.resolve()),
            "sha256": sha256(raw),
            "line_count": len(raw.splitlines()),
        }
        report["chunking_report"] = {
            "path": str(args.chunking_report.resolve()),
            "sha256": sha256(report_raw),
        }
        upstream = read_chunking_report(report_raw, raw, args.embedding_model)
        settings = EmbeddingSettings(
            embedding_model=args.embedding_model,
            embedding_model_version=upstream["settings"].get("embedding_model_version"),
            dimensions=args.dimensions,
        )
        settings.validate()
        report["settings"] = asdict(settings)
        counter = counter if counter is not None else chunking.TiktokenCounter()
        report["tokenizer"] = dict(counter.identity)
        chunks = read_chunks(
            raw,
            counter=counter,
            max_tokens=upstream["settings"]["max_tokens"],
            progress=not args.no_progress,
        )
        require(
            upstream["summary"].get("chunks") == len(chunks),
            "청킹 보고서 청크 수 불일치",
        )
        require(
            all(
                c.get("chunking_version") == upstream.get("chunking_version")
                and c.get("embedding_template_version")
                == upstream.get("embedding_template_version")
                for c in chunks
            ),
            "청크와 청킹 보고서의 버전이 다릅니다.",
        )
        cache = (
            load_checkpoint(args.checkpoint, settings)
            if args.resume
            else empty_checkpoint(settings)
        )
        if args.resume:
            persisted_usage = dict(cache["confirmed_usage"])
        unique = {c["embedding_text_hash"]: c for c in chunks}
        reused_hashes = set(unique).intersection(cache["vectors"])
        completed_hashes = set(reused_hashes)
        batches = build_batches(
            [c for digest, c in unique.items() if digest not in reused_hashes],
            args.batch_size,
            args.batch_max_tokens,
        )
        report["plan"] = {
            "input_chunks": len(chunks),
            "unique_inputs": len(unique),
            "reused_unique_inputs": len(reused_hashes),
            "pending_batches": len(batches),
            "pending_unique_input_tokens": sum(
                c["embedding_token_count"] for batch in batches for c in batch
            ),
        }
        if args.dry_run:
            # 캐시·입력 검증까지만 수행하며 키 조회·클라이언트 생성·파일 저장을 하지 않습니다.
            report["status"] = "dry_run"
        else:
            if batches and client is None:
                owned_client = OpenAIEmbeddingClient(
                    timeout=args.timeout, max_retries=args.max_retries
                )
                client = owned_client
            # --overwrite는 캐시까지 새로 시작합니다. --resume만 기존 벡터를 재사용합니다.
            # 유료 요청 전에 체크포인트와 running 보고서의 저장 경로를 모두 확인합니다.
            report["status"] = "running"
            common.write_outputs(
                [
                    (args.checkpoint, render_json(cache)),
                    (args.report, render_json(report)),
                ],
                overwrite=args.resume or args.overwrite,
            )
            report_initialized = True
            persisted_usage = dict(cache["confirmed_usage"])
            with tqdm(
                total=len(unique),
                initial=len(reused_hashes),
                desc="임베딩 생성",
                unit="입력",
                disable=args.no_progress,
            ) as bar:
                for batch in batches:
                    active_batch = batch
                    response = client.create(
                        [c["embedding_text"] for c in batch], settings
                    )
                    vectors, usage = validate_response(response, len(batch), settings)
                    for chunk, vector in zip(batch, vectors, strict=True):
                        cache["vectors"][chunk["embedding_text_hash"]] = vector
                    for key, count in usage.items():
                        cache["confirmed_usage"][key] += count
                        report["confirmed_usage_this_run"][key] += count
                    report["validated_api_batches_this_run"] += 1
                    save_checkpoint(args.checkpoint, cache, overwrite=True)
                    persisted_usage = dict(cache["confirmed_usage"])
                    completed_hashes.update(c["embedding_text_hash"] for c in batch)
                    bar.update(len(batch))
                    active_batch = []
            # 중복 입력은 벡터 하나를 공유해도 결과는 원래 순서의 chunk_id마다 한 줄씩 냅니다.
            output = "".join(
                json.dumps(
                    embedding_record(
                        c, cache["vectors"][c["embedding_text_hash"]], settings
                    ),
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
                for c in chunks
            )
            common.write_outputs(
                [(args.output, output)], overwrite=args.resume or args.overwrite
            )
            report.update(
                status="completed",
                output_published=True,
                output={"path": str(args.output.resolve()), "sha256": sha256(output)},
            )
        exit_code = 0
    except KeyboardInterrupt:
        report["status"] = "interrupted"
        report["errors"].append(
            {"error": "사용자가 실행을 중단했습니다. 체크포인트로 재개할 수 있습니다."}
        )
        exit_code = 130
    except (OSError, ValueError, RuntimeError, ImportError) as error:
        report["status"] = "failed"
        failed_hashes = {c["embedding_text_hash"] for c in active_batch}
        report["errors"].append({"error": str(error)})
    finally:
        if owned_client is not None:
            try:
                owned_client.close()
            except Exception:  # noqa: BLE001 - 자원 정리 오류가 결과 보고를 막지 않게 합니다.
                # 연결 정리의 실패 때문에 이미 저장한 결과·실패 보고를 잃지 않습니다.
                report.setdefault("warnings", []).append(
                    "SDK 연결 자원 정리에 실패했습니다."
                )

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["chunks"] = [
        {
            "chunk_id": c["chunk_id"],
            "embedding_text_hash": c["embedding_text_hash"],
            "status": (
                "reused"
                if c["embedding_text_hash"] in reused_hashes
                else "embedded"
                if c["embedding_text_hash"] in completed_hashes
                else "failed"
                if c["embedding_text_hash"] in failed_hashes
                else "pending"
            ),
        }
        for c in chunks
    ]
    report["summary"] = {
        "input_chunks": len(chunks),
        "ready_chunks": sum(
            c["embedding_text_hash"] in completed_hashes for c in chunks
        ),
        "failed_chunks": sum(c["embedding_text_hash"] in failed_hashes for c in chunks),
        "pending_chunks": sum(
            c["embedding_text_hash"] not in completed_hashes | failed_hashes
            for c in chunks
        ),
    }
    if cache is not None:
        report["checkpoint"] = {"path": str(args.checkpoint.resolve())}
    if persisted_usage is not None:
        # 디스크 저장 실패 시 이번 응답 사용량과 실제 체크포인트 누적값을 구분합니다.
        report["confirmed_usage_cache_total"] = persisted_usage
    if not args.dry_run:
        common.write_outputs(
            [(args.report, render_json(report))],
            overwrite=report_initialized or args.resume or args.overwrite,
        )
    for error in report["errors"]:
        print(f"임베딩 오류: {error['error']}", file=sys.stderr)
    print(
        json.dumps(
            {"status": report["status"], **report.get("plan", {}), **report["summary"]},
            ensure_ascii=False,
        )
    )
    return exit_code


# ---------------------------------------------------------------------------
# 6. CLI: .env 로드는 uv에 맡기고 스크립트에서는 환경변수만 읽습니다.
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    """입출력·배치·재개 옵션을 받고 실제 실행 여부는 dry-run으로 구분합니다."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ARTIFACTS / "chunks.jsonl")
    parser.add_argument(
        "--chunking-report",
        type=Path,
        help="기본값: 입력과 같은 폴더의 chunking-report.json",
    )
    parser.add_argument("--output", type=Path, default=ARTIFACTS / "embeddings.jsonl")
    parser.add_argument(
        "--report", type=Path, default=ARTIFACTS / "embedding-report.json"
    )
    parser.add_argument(
        "--checkpoint", type=Path, default=ARTIFACTS / "embedding-checkpoint.json"
    )
    parser.add_argument("--embedding-model", choices=[MODEL], default=MODEL)
    parser.add_argument("--dimensions", type=int, default=1536)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--batch-max-tokens", type=int, default=24000)
    parser.add_argument(
        "--timeout", type=float, default=60.0, help="API 요청 제한 시간(초)"
    )
    parser.add_argument(
        "--max-retries", type=int, default=3, help="SDK의 요청별 최대 재시도 횟수"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume",
        action="store_true",
        help="체크포인트를 재사용하고 최종 결과·보고서 갱신",
    )
    mode.add_argument(
        "--overwrite", action="store_true", help="기존 캐시를 재사용하지 않고 새로 생성"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="API·키 조회·파일 저장 없이 입력과 배치 계획 검증",
    )
    parser.add_argument("--no-progress", action="store_true", help="tqdm 표시 생략")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except (OSError, ValueError, RuntimeError) as error:
        print(f"임베딩 실패: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
