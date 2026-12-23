"""폼의 발급·추가 확인·완료를 보존한다. 제출은 업무 트랜잭션 안에서만 처리한다."""

from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json
from uuid import UUID, uuid4

from fastapi import Request
from sqlalchemy import select, text
from sqlalchemy.engine import Engine

from .clock import Clock
from .database import connection, transaction
from .patients import patients
from .security_db import form_events
from .web import UserError, audit, render


def conflict() -> UserError:
    return UserError("요청이나 대상이 달라졌습니다. 장부를 다시 조회해 주세요.", 409)


def digest(value) -> str:
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def submitted_fields(request: Request) -> dict[str, list[str]]:
    """검증 전의 입력을 비교한다. 재로그인하면 달라지는 CSRF는 별도로 확인한다."""
    form = await request.form()
    fields = {}
    for name in form:
        values = form.getlist(name)
        if any(not isinstance(v, str) for v in values) or (len(values) != 1 and name != "exam_kinds"):
            raise UserError("입력 항목을 다시 확인해 주세요.", 422)
        if name != "csrf_token":
            fields[name] = values
    return fields


class FormJournal:
    def __init__(self, engine: Engine | None, clock: Clock):
        self.engine = engine
        self.clock = clock
        self._demo = {}

    def append(self, key, actor, operation, phase, fingerprint="", targets=None, result_id=None):
        now = self.clock.now()
        row = dict(id=uuid4(), request_id=key, actor_id=actor, operation=operation, phase=phase,
                   fingerprint=fingerprint, targets=targets or [], result_id=result_id, created_at=now, updated_at=now)
        if self.engine is None:
            self._demo.setdefault(key, {})[phase] = row
        else:
            with transaction(self.engine) as db:
                db.execute(form_events.insert().values(**row))
        return row

    def issue(self, actor: UUID | None, operation: str, targets=None) -> UUID:
        key = uuid4()
        self.append(key, actor, operation, "ISSUED", targets=targets)
        return key

    def owns_result(self, actor: UUID | None, operation: str, result_id: UUID) -> bool:
        if self.engine is None:
            return any(row["operation"] == operation and row["result_id"] == result_id
                       for rows in self._demo.values() if (row := rows.get("DONE")))
        c = form_events.c
        with connection(self.engine) as db:
            return db.scalar(select(c.id).where(c.actor_id == actor, c.operation == operation,
                                                c.phase == "DONE", c.result_id == result_id)) is not None

    def lock(self) -> None:
        # 접수 전 후보 조회와 일괄 처리의 전체 집합 조회 사이에 새 행이 끼어들지 않게 한다.
        if self.engine is not None:
            with connection(self.engine) as db:
                if not db.in_transaction():
                    raise RuntimeError("TRANSACTION_REQUIRED")
                db.execute(text("SELECT pg_advisory_xact_lock(7340013)"))

    def begin(self, actor: UUID | None, operation: str, fields: dict[str, list[str]], *,
              per_request: bool = False) -> "Submission":
        try:
            raw = fields["request_id"][0]
            key = UUID(raw)
            if key.version != 4 or str(key) != raw:
                raise ValueError
        except (KeyError, ValueError):
            raise UserError("요청 번호를 확인할 수 없습니다. 화면을 다시 열어 주세요.", 422) from None
        if not per_request:
            self.lock()
        if self.engine is None:
            rows = self._demo.get(key, {})
        else:
            with connection(self.engine) as db:
                if per_request:
                    # 같은 전송만 직렬화한다. 다른 요청의 원행 경합을 집합 잠금 뒤에 숨기지 않는다.
                    if not db.in_transaction():
                        raise RuntimeError("TRANSACTION_REQUIRED")
                    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                               {"key": "form:" + str(key)})
                query = select(form_events).where(form_events.c.request_id == key)
                rows = {r.phase: r for r in db.execute(query).mappings()}
        issued = rows.get("ISSUED")
        if not issued or any(row["actor_id"] != actor or row["operation"] != operation for row in rows.values()):
            raise conflict()
        done = rows.get("DONE")
        if done and done["fingerprint"] != digest(fields):
            raise conflict()
        challenge = rows.get("REPEAT")
        if challenge and challenge["fingerprint"] != digest({k: v for k, v in fields.items() if k != "confirm_repeat"}):
            raise conflict()
        return Submission(self, key, actor, operation, fields, issued["targets"], challenge,
                          done["result_id"] if done else None)


@dataclass
class Submission:
    journal: FormJournal
    key: UUID
    actor: UUID | None
    operation: str
    fields: dict[str, list[str]]
    targets: list
    challenge: dict | None
    result_id: UUID | None

    def needs_confirmation(self, candidates: list[str]) -> bool:
        candidates = sorted(candidates)
        token = self.fields.get("confirm_repeat")
        if self.challenge:
            if candidates != self.challenge["targets"] or (token and token != [str(self.challenge["id"])]):
                raise conflict()
            return not token
        if token:
            raise conflict()
        if not candidates:
            return False
        self.challenge = self.journal.append(self.key, self.actor, self.operation, "REPEAT",
                                             digest(self.fields), candidates)
        return True

    def prompt(self, request: Request, back: str, *, ledger: str, chart_no: str, day: date,
               summary: str, audit_target: str, reference: UUID | None = None):
        # 목록과 같은 조회 범위다. 접속기록에는 차트번호 대신 기존 환자 UUID만 남긴다.
        chart = chart_no.strip()
        if self.journal.engine is not None:
            with connection(self.journal.engine) as db:
                patient_id = db.scalar(select(patients.c.id).where(patients.c.chart_no == chart))
            if patient_id is None:
                raise conflict()
            audit(request, "LIST", audit_target, subjects=[str(patient_id)])
        return render(request, "confirm_repeat.html", {
            "fields": self.fields, "back": back, "confirmation": self.challenge["id"],
            "candidates": self.challenge["targets"], "ledger": ledger, "day": day,
            "masked_chart": "••" + chart[max(1, len(chart) - 4):], "summary": summary, "reference": reference,
        }, status_code=409)

    def complete(self, result_id: UUID) -> None:
        self.journal.append(self.key, self.actor, self.operation, "DONE", digest(self.fields), result_id=result_id)
