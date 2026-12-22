"""독립 관리 명령. DB 원문을 내보내지 않고 검증된 순번·해시만 교환한다."""

import argparse
import json
import os
from pathlib import Path
import re
import sys


def parse(raw: str) -> dict:
    data = json.loads(raw)
    if (not isinstance(data, dict) or set(data) != {"count", "last_hash"}
            or type(data["count"]) is not int or data["count"] < 1
            or not isinstance(data["last_hash"], str) or not re.fullmatch("[0-9a-f]{64}", data["last_hash"])):
        raise ValueError("INVALID_CHECKPOINT")
    return data


def compare(logger, raw: str, *, advance: bool = False) -> str:
    if not raw.strip():
        return "NO_BASELINE"
    try:
        baseline = parse(raw)
    except ValueError:
        return "INVALID_BASELINE"
    count = baseline["count"]
    result = logger.verify(anchors={count: baseline["last_hash"]})
    if not result["ok"]:
        return "MISMATCH"
    if result["count"] < count:
        return "TAIL_MISSING"
    if advance:
        return json.dumps({"count": result["count"], "last_hash": result["last"].hash})
    return "MATCH" if result["count"] == count else "APPENDED"


def issue(logger) -> str:
    result = logger.verify()
    if not result["ok"] or not result["count"]:
        raise ValueError("NO_VERIFIED_LOG")
    return json.dumps({"count": result["count"], "last_hash": result["last"].hash})


def store(path: Path, raw: str, approval: Path) -> None:
    from app.kernel.export_path import inside_directory, local_directory
    from scripts.ledger_start import ROOT, approved_folder, forbidden_components

    folder = local_directory(path.parent, forbidden_components())
    if inside_directory(folder, approved_folder(approval)) or inside_directory(folder, ROOT):
        raise ValueError("CHECKPOINT_NOT_ISOLATED")
    payload = json.dumps(parse(raw)) + "\n"
    # 관리자가 통제하는 독립 매체에서만 새 파일로 보관한다.
    with open(path, "x", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        file.write(payload)


def main() -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("issue")
    commands.add_parser("compare")
    commands.add_parser("advance")
    writer = commands.add_parser("store")
    writer.add_argument("path", type=Path)
    writer.add_argument("--approval", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "store":
        store(args.path, sys.stdin.read(), args.approval)
        return 0

    from sqlalchemy import create_engine, text
    from app.kernel.access_log import AccessLogger

    engine = create_engine("postgresql+psycopg://")
    with engine.connect() as db:
        if db.scalar(text("SELECT session_user")) != "nexus_backup":
            raise ValueError("READER_REQUIRED")
    logger = AccessLogger(engine)
    if args.command == "issue":
        print(issue(logger))
        return 0
    status = compare(logger, sys.stdin.read(), advance=args.command == "advance")
    print(status)
    return 0 if status in {"MATCH", "APPENDED"} or status.startswith("{") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit("CHECKPOINT_FAILED") from None
