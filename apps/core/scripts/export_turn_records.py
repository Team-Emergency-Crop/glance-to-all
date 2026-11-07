"""턴 기록 SQLite(TURN_RECORD_DB)를 jsonl로 내보낸다. 표준 라이브러리만 쓰며 DB는 읽기 전용으로 연다.

예: python export_turn_records.py --db /data/turns.db --out turns.jsonl
컨테이너: docker compose exec -T core python /app/scripts/export_turn_records.py > turns.jsonl
"""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

COLUMNS = (
    "ts", "session_id", "turn_id", "trigger", "artwork_id", "context_version",
    "question", "answer", "status", "reason", "sources", "timings",
)


def export(db_path: str, out, since: str | None = None) -> int:
    db = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        query = f"SELECT {', '.join(COLUMNS)} FROM turn_records"
        params: tuple = ()
        if since:
            query += " WHERE ts >= ?"
            params = (since,)
        count = 0
        for values in db.execute(query + " ORDER BY id", params):
            row = dict(zip(COLUMNS, values))
            row["sources"] = json.loads(row["sources"])
            row["timings"] = json.loads(row["timings"])
            out.write(json.dumps(row, ensure_ascii=False) + "\n")
            count += 1
        return count
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=os.environ.get("TURN_RECORD_DB", ""), help="기본값: TURN_RECORD_DB")
    parser.add_argument("--out", help="출력 파일. 생략하면 표준 출력")
    parser.add_argument("--since", help="이 ISO 시각(UTC) 이후만 내보냄")
    args = parser.parse_args(argv)
    if not args.db:
        parser.error("--db 또는 TURN_RECORD_DB가 필요합니다.")
    if not Path(args.db).is_file():
        parser.error(f"DB 파일이 없습니다: {args.db}")
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as out:
            count = export(args.db, out, args.since)
    else:
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")
        count = export(args.db, sys.stdout, args.since)
    print(f"{count} rows", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
