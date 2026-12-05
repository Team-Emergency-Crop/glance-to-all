"""Serve a browser view and JSONL export of the existing turn record database."""

import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from starlette.background import BackgroundTask

from glance_core.orchestration.turn_record import ENV_NAME as DB_ENV
from glance_core.orchestration.tts_audio import ENV_NAME as AUDIO_ENV, turn_audio_suffix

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
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; media-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}
_STATUS = {"completed": "완료", "cancelled": "취소", "error": "실패"}
_TRIGGER = {"user_speech": "사용자 발화", "auto_commentary": "자동 해설", "fixed_notice": "고정 안내"}
_RECOGNITION = {"recognized": "작품 인식됨", "unrecognized": "확정 작품 없음"}
_AUDIO_NAME = re.compile(r"[0-9]{8}T[0-9]{12}Z_[A-Za-z0-9_-]+\.wav")


def _audio_directories() -> list[Path]:
    # Recording may be disabled after filming. Keep serving existing files from
    # the persistent directory beside turns.db (Compose: /data/tts).
    db = os.environ.get(DB_ENV, "").strip()
    directories = [Path(db).parent / "tts" if db else Path("/data/tts")]
    if configured := os.environ.get(AUDIO_ENV, "").strip():
        directories.insert(0, Path(configured))
    return list(dict.fromkeys(directories))


def _audio_files() -> dict[str, list[str]]:
    found: dict[str, set[str]] = {}
    for directory in _audio_directories():
        try:
            for path in directory.glob("*.wav"):
                if _AUDIO_NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                    suffix = path.name.split("_", 1)[1]
                    found.setdefault(suffix, set()).add(path.name)
        except OSError:
            continue
    return {suffix: sorted(names) for suffix, names in found.items()}


def _audio_response(name: str, download: bool):
    if _AUDIO_NAME.fullmatch(name):
        for directory in _audio_directories():
            path = directory / name
            try:
                if not path.is_symlink() and path.is_file():
                    return FileResponse(
                        path, media_type="audio/wav", filename=name, headers=_HEADERS,
                        content_disposition_type="attachment" if download else "inline",
                    )
            except OSError:
                continue
    return HTMLResponse("저장된 TTS 음성 파일을 찾을 수 없습니다.", status_code=404, headers=_HEADERS)


def _connect(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def _page(path: str, before: int | None, filters: dict[str, str]) -> list[sqlite3.Row]:
    clauses: list[str] = []
    params: list[str | int] = []
    if before is not None:
        clauses.append("id < ?")
        params.append(before)
    for column in ("status", "trigger"):
        if value := filters.get(column):
            clauses.append(f"{column} = ?")
            params.append(value)
    if recognition := filters.get("recognition"):
        # A turn stores the confirmed artwork ID, if one was available.
        operator = "IS NOT NULL" if recognition == "recognized" else "IS NULL"
        clauses.append(f"NULLIF(artwork_id, '') {operator}")

    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(_connect(path)) as db:
        rows = db.execute(
            f"SELECT {_COLUMNS} FROM turn_records{where} ORDER BY id DESC LIMIT ?",
            (*params, _PAGE_SIZE + 1),
        ).fetchall()
        return rows, _client_metrics(db, rows[:_PAGE_SIZE])


ClientMetrics = dict[tuple[str, str], list[dict]]


def _client_metrics(db: sqlite3.Connection, rows: list[sqlite3.Row] | None = None) -> ClientMetrics:
    """turn_records 행과 같은 (session_id, turn_id)의 클라이언트 측정. 표가 없는 이전 DB면 비어 있다."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'client_metrics'").fetchone() is None:
        return {}
    query = "SELECT session_id, turn_id, input_mode, status, reason, timings, counts FROM client_metrics"
    params: list[str] = []
    if rows is not None:
        turn_ids = sorted({row["turn_id"] for row in rows})
        if not turn_ids:
            return {}
        query += f" WHERE turn_id IN ({','.join('?' * len(turn_ids))})"
        params = turn_ids
    found: ClientMetrics = {}
    for metric in db.execute(query + " ORDER BY id", params):
        entry = {
            "input_mode": metric["input_mode"], "status": metric["status"], "reason": metric["reason"],
            "timings": json.loads(metric["timings"]), "counts": json.loads(metric["counts"]),
        }
        found.setdefault((metric["session_id"], metric["turn_id"]), []).append(entry)
    return found


def _download(path: str) -> StreamingResponse:
    # Finish the SQLite read before sending the response, so a slow client does not pin the WAL.
    output = SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
    try:
        with closing(_connect(path)) as db:
            client = _client_metrics(db)
            for row in db.execute(f"SELECT {_COLUMNS} FROM turn_records ORDER BY id"):
                record = dict(row)
                del record["id"]
                record["sources"] = json.loads(record["sources"])
                record["timings"] = json.loads(record["timings"])
                record["client_metrics"] = client.get((row["session_id"], row["turn_id"]), [])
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


def _card(row: sqlite3.Row, client: list[dict], audio: list[str]) -> str:
    status = row["status"]
    client_text = json.dumps(client, ensure_ascii=False) if client else None
    trigger = row["trigger"]
    recognition = "recognized" if row["artwork_id"] else "unrecognized"
    time = datetime.fromisoformat(row["ts"]).astimezone(_KST).strftime("%Y.%m.%d %H:%M:%S")
    audio_links = "".join(
        '<div class="turn-audio">'
        f'<audio controls preload="none" aria-label="TTS 음성 {index}" '
        f'src="{_PATH}?{escape(urlencode({"audio": name}))}"></audio>'
        f'<a class="audio-download" href="{_PATH}?{escape(urlencode({"audio": name, "download": 1}))}" download>'
        f'WAV 다운로드{f" ({index})" if len(audio) > 1 else ""}</a></div>'
        for index, name in enumerate(audio, 1)
    ) or '<span class="audio-unavailable">저장된 음성 없음</span>'
    if audio and status != "completed":
        audio_links += '<p class="audio-note">중단되기 전까지 전송된 음성입니다.</p>'
    return f"""
    <section class="turn-card">
      <div class="meta">
        <span class="pill {_text(status)}">{_text(_STATUS.get(status, status))}</span>
        <span class="pill {recognition}">{_RECOGNITION[recognition]}</span>
        <span>{_text(_TRIGGER.get(trigger, trigger))}</span>
        <time datetime="{_text(row['ts'])}">{time} KST</time>
      </div>
      <dl>
        <dt>질문</dt><dd>{_text(row['question'])}</dd>
        <dt>답변</dt><dd>{_text(row['answer'])}</dd>
        <dt>TTS 음성</dt><dd>{audio_links}</dd>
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
          <dt>클라이언트 측정</dt><dd>{_text(client_text)}</dd>
        </dl>
      </details>
    </section>"""


def _filter_select(name: str, label: str, choices: dict[str, str], selected: str) -> str:
    options = []
    for value, text in {"": "전체", **choices}.items():
        marker = " selected" if value == selected else ""
        options.append(f'<option value="{value}"{marker}>{text}</option>')
    return (
        f'<label for="filter-{name}">{label}'
        f'<select id="filter-{name}" name="{name}">{"".join(options)}</select></label>'
    )


def _page_url(filters: dict[str, str], before: int | None = None) -> str:
    params: dict[str, str | int] = dict(filters)
    if before is not None:
        params["before"] = before
    return f"{_PATH}?{escape(urlencode(params))}" if params else _PATH


def _render(
    page: tuple[list[sqlite3.Row], ClientMetrics], before: int | None, filters: dict[str, str]
) -> str:
    rows, client = page
    visible = rows[:_PAGE_SIZE]
    audio = _audio_files()
    empty = "조건에 맞는 턴 기록이 없습니다." if filters else "표시할 턴 기록이 없습니다."
    cards = "".join(
        _card(
            row, client.get((row["session_id"], row["turn_id"]), []),
            audio.get(turn_audio_suffix(row["session_id"], row["turn_id"], row["trigger"]), []),
        ) for row in visible
    ) or f'<section class="empty">{empty}</section>'
    selects = "".join(
        _filter_select(name, label, choices, filters.get(name, ""))
        for name, label, choices in (
            ("status", "상태", _STATUS),
            ("recognition", "작품 인식", _RECOGNITION),
            ("trigger", "턴 유형", _TRIGGER),
        )
    )
    links = []
    if before is not None:
        links.append(f'<a href="{_page_url(filters)}">최신 기록</a>')
    if len(rows) > _PAGE_SIZE:
        links.append(f'<a href="{_page_url(filters, visible[-1]["id"])}">이전 기록</a>')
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
    <form class="record-filters" action="{_PATH}" method="get" aria-label="턴 기록 필터">
      {selects}
      <div class="filter-actions">
        <button type="submit">필터 적용</button>
        <a href="{_PATH}">초기화</a>
      </div>
    </form>
    {cards}
    {navigation}
  </main>
</body>
</html>"""


@router.get(_PATH, include_in_schema=False)
def turn_records(
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    download: bool = False,
    status: Literal["", "completed", "cancelled", "error"] = "",
    trigger: Literal["", "user_speech", "auto_commentary", "fixed_notice"] = "",
    recognition: Literal["", "recognized", "unrecognized"] = "",
    audio: Annotated[str | None, Query(max_length=240)] = None,
):
    if audio is not None:
        return _audio_response(audio, download)
    path = os.environ.get(DB_ENV, "").strip()
    if path:
        try:
            if download:
                return _download(path)
            filters = {
                name: value
                for name, value in (("status", status), ("trigger", trigger), ("recognition", recognition))
                if value
            }
            return HTMLResponse(_render(_page(path, before, filters), before, filters), headers=_HEADERS)
        except (sqlite3.Error, OSError, ValueError):
            pass
    return HTMLResponse("턴 기록을 읽을 수 없습니다.", status_code=503, headers=_HEADERS)
