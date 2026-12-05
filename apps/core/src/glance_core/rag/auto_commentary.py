"""
작품별 사전 해설 JSONL. 세션 상태나 외부 클라이언트를 소유하지 않습니다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from types import MappingProxyType

from .config import RagConfigurationError

SCHEMA_VERSION = "gta-auto-intro-v1"


def _text(row: dict, key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key}는 비어 있지 않은 문자열이어야 합니다")
    
    return value


def _hash(row: dict, key: str) -> str:
    value = _text(row, key)
    if re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError(f"{key}는 SHA-256이어야 합니다")
    
    return value


def _object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("중복 JSON 필드")
        result[key] = value

    return result


@dataclass(frozen=True)
class IntroSource:
    parent_doc_id: str
    chunk_id: str
    title: str
    source: str
    source_url: str | None
    record_ids: tuple[str, ...]
    text_hash: str

    def label(self) -> str:
        location = f" · {self.source_url}" if self.source_url else ""
        return f"{self.source} · {self.title}{location} [{self.parent_doc_id}; {self.chunk_id}]"


@dataclass(frozen=True)
class PrecomputedIntro:
    artwork_id: str
    language: str
    intro_version: str
    text: str
    sources: tuple[IntroSource, ...]
    kb_version: str
    display_summary: str | None = None


class PrecomputedIntroStore:
    """
    한 작품·언어당 활성 해설 한 개를 보관하는 불변 조회 테이블입니다.
    """

    def __init__(self, entries: tuple[PrecomputedIntro, ...]) -> None:
        indexed = {}
        for entry in entries:
            key = (entry.artwork_id, entry.language)
            if key in indexed:
                raise RagConfigurationError("사전 해설의 작품·언어가 중복되었습니다")
            
            indexed[key] = entry
        self._entries = MappingProxyType(indexed)

    def get(self, artwork_id: str, language: str) -> PrecomputedIntro | None:
        return self._entries.get((artwork_id, language))

    @classmethod
    def from_jsonl(cls, content: str, *, collection: str | None = None) -> PrecomputedIntroStore:
        entries = []
        for number, line in enumerate(content.splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line, object_pairs_hook=_object)
                if not isinstance(row, dict) or row.get("schema_version") != SCHEMA_VERSION:
                    raise ValueError("지원하지 않는 schema_version")
                
                artwork_id = _text(row, "artwork_id")
                if artwork_id != artwork_id.strip() or artwork_id.upper() == "UNKNOWN":
                    raise ValueError("유효한 작품 ID가 필요합니다")

                versions = row.get("sources_by_collection", {})
                if not isinstance(versions, dict):
                    raise ValueError("컬렉션별 출처는 객체여야 합니다")
                if collection in versions:
                    version = versions[collection]
                    if not isinstance(version, dict) or set(version) != {"sources", "kb_version"}:
                        raise ValueError("컬렉션별 출처에는 sources와 kb_version이 필요합니다")
                    row.update(version)
                
                sources = row.get("sources")
                if not isinstance(sources, list) or not sources:
                    raise ValueError("사전 해설에는 출처가 필요합니다")
                
                parsed = []
                for source in sources:
                    if not isinstance(source, dict):
                        raise ValueError("출처는 객체여야 합니다")
                    
                    records = source.get("record_ids")
                    if (not isinstance(records, list) or not records
                            or any(not isinstance(value, str) or not value.strip() for value in records)
                            or len(set(records)) != len(records)):
                        raise ValueError("출처의 record_ids가 올바르지 않습니다")
                    
                    url = source.get("source_url")
                    if url is not None and (not isinstance(url, str) or not url.strip()):
                        raise ValueError("source_url은 비어 있지 않은 문자열 또는 null이어야 합니다")
                    
                    parsed.append(IntroSource(
                        parent_doc_id=_text(source, "parent_doc_id"),
                        chunk_id=_text(source, "chunk_id"),
                        title=_text(source, "title"),
                        source=_text(source, "source"),
                        source_url=url,
                        record_ids=tuple(records),
                        text_hash=_hash(source, "text_hash"),
                    ))
                if len({source.chunk_id for source in parsed}) != len(parsed):
                    raise ValueError("출처 청크 ID가 중복되었습니다")
                
                entries.append(PrecomputedIntro(
                    artwork_id=artwork_id,
                    language=_text(row, "language"),
                    intro_version=_text(row, "intro_version"),
                    text=_text(row, "text"),
                    sources=tuple(parsed),
                    kb_version=_hash(row, "kb_version"),
                    display_summary=(
                        " ".join(_text(row, "display_summary").split())
                        if row.get("display_summary") is not None else None
                    ),
                ))
            except (ValueError, TypeError, KeyError) as error:
                raise RagConfigurationError(f"사전 해설 JSONL {number}행: {error}") from error
        
        if not entries:
            raise RagConfigurationError("사전 해설 JSONL이 비어 있습니다")
        
        return cls(tuple(entries))


@lru_cache(maxsize=4)
def load_precomputed_intros(collection: str | None = None) -> PrecomputedIntroStore:
    """
    첫 자동 해설 호출에서 읽고 재사용합니다. 파일 갱신은 앱 재시작 때 적용합니다.
    """
    try:
        content = files(__package__).joinpath("auto_commentaries.jsonl").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise RagConfigurationError("패키지의 자동 해설 JSONL을 읽을 수 없습니다") from error
    
    return PrecomputedIntroStore.from_jsonl(content, collection=collection)
