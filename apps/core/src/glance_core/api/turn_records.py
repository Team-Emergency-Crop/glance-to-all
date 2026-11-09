"""Serve a browser view and JSONL export of the existing turn record database."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from glance_core.orchestration.turn_record import ENV_NAME as DB_ENV

router = APIRouter()
_PATH = "/team/turn-records"
_PAGE_SIZE = 25
_KST = timezone(timedelta(hours=9))
_COLUMNS = (
    "id, ts, session_id, turn_id, trigger, artwork_id, context_version, "
    "question, answer, status, reason, sources, timings"
)
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}
_STATUS = {"completed": "완료", "cancelled": "취소", "error": "오류"}
_TRIGGER = {"user_speech": "사용자 발화", "auto_commentary": "자동 해설", "fixed_notice": "고정 안내"}


def _connect(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def _page(path: str, before: int | None) -> list[sqlite3.Row]:
    with closing(_connect(path)) as db:
        if before is None:
            return db.execute(
                f"SELECT {_COLUMNS} FROM turn_records ORDER BY id DESC LIMIT ?", (_PAGE_SIZE + 1,)
            ).fetchall()
        return db.execute(
            f"SELECT {_COLUMNS} FROM turn_records WHERE id < ? ORDER BY id DESC LIMIT ?",
            (before, _PAGE_SIZE + 1),
        ).fetchall()


def _download(path: str) -> StreamingResponse:
    # Finish the SQLite read before sending the response, so a slow client does not pin the WAL.
    output = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
    try:
        with closing(_connect(path)) as db:
            for row in db.execute(f"SELECT {_COLUMNS} FROM turn_records ORDER BY id"):
                record = dict(row)
                del record["id"]
                record["sources"] = json.loads(record["sources"])
                record["timings"] = json.loads(record["timings"])
                output.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
        output.seek(0)
        return StreamingResponse(
            iter(lambda: output.read(64 * 1024), b""),
            media_type="application/x-ndjson",
            headers={**_HEADERS, "Content-Disposition": 'attachment; filename="turns.jsonl"'},
            background=BackgroundTask(output.close),
        )
    except BaseException:
        output.close()
        raise


def _text(value: object) -> str:
    return "—" if value is None or value == "" else escape(str(value))


def _card(row: sqlite3.Row) -> str:
    status = row["status"]
    trigger = row["trigger"]
    time = datetime.fromisoformat(row["ts"]).astimezone(_KST).strftime("%Y.%m.%d %H:%M:%S")
    return f"""
    <section class="turn-card">
      <div class="meta">
        <span class="pill {_text(status)}">{_text(_STATUS.get(status, status))}</span>
        <span>{_text(_TRIGGER.get(trigger, trigger))}</span>
        <time datetime="{_text(row['ts'])}">{time} KST</time>
      </div>
      <dl>
        <dt>질문</dt><dd>{_text(row['question'])}</dd>
        <dt>답변</dt><dd>{_text(row['answer'])}</dd>
      </dl>
      <details>
        <summary>턴 상세</summary>
        <dl>
          <dt>작품</dt><dd>{_text(row['artwork_id'])}</dd>
          <dt>문맥 버전</dt><dd>{_text(row['context_version'])}</dd>
          <dt>종료 사유</dt><dd>{_text(row['reason'])}</dd>
          <dt>세션 ID</dt><dd>{_text(row['session_id'])}</dd>
          <dt>턴 ID</dt><dd>{_text(row['turn_id'])}</dd>
          <dt>출처</dt><dd>{_text(row['sources'])}</dd>
          <dt>처리 시간</dt><dd>{_text(row['timings'])}</dd>
        </dl>
      </details>
    </section>"""


def _render(rows: list[sqlite3.Row], before: int | None) -> str:
    visible = rows[:_PAGE_SIZE]
    cards = "".join(_card(row) for row in visible) or '<section class="empty">표시할 턴 기록이 없습니다.</section>'
    links = []
    if before is not None:
        links.append(f'<a href="{_PATH}">최신 기록</a>')
    if len(rows) > _PAGE_SIZE:
        links.append(f'<a href="{_PATH}?before={visible[-1]["id"]}">이전 기록</a>')
    navigation = f'<nav class="page-links" aria-label="기록 페이지 이동">{"".join(links)}</nav>' if links else ""
    return f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light">
  <title>턴 기록 | Glance-To-All</title>
  <link rel="stylesheet" href="/styles/development.css">
  <link rel="stylesheet" href="/styles/turn-records.css">
</head>
<body>
  <main id="turn-records">
    <nav class="page-nav" aria-label="개발 화면 이동"><a href="/">← 개발 연결 확인</a></nav>
    <header class="page-header">
      <div>
        <p class="eyebrow">GLANCE-TO-ALL · TURN RECORDS</p>
        <h1>턴 기록</h1>
        <p class="intro">질문과 답변을 최신 순서로 확인합니다.</p>
      </div>
      <a class="button-link" href="{_PATH}?download=1">전체 JSONL 다운로드</a>
    </header>
    {cards}
    {navigation}
  </main>
</body>
</html>"""


def _enabled() -> bool:
    return os.environ.get("TURN_RECORD_WEB_ENABLED", "").strip().lower() == "true"


@router.head(_PATH, include_in_schema=False)
def turn_records_available() -> Response:
    return Response(status_code=200 if _enabled() else 404, headers=_HEADERS)


@router.get(_PATH, include_in_schema=False)
def turn_records(
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    download: bool = False,
):
    if not _enabled():
        return HTMLResponse("페이지를 찾을 수 없습니다.", status_code=404, headers=_HEADERS)
    path = os.environ.get(DB_ENV, "").strip()
    if path:
        try:
            if download:
                return _download(path)
            return HTMLResponse(_render(_page(path, before), before), headers=_HEADERS)
        except (sqlite3.Error, OSError, ValueError):
            pass
    return HTMLResponse("턴 기록을 읽을 수 없습니다.", status_code=503, headers=_HEADERS)
