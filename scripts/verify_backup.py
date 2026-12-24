"""전용 Compose 프로젝트의 합성 DB만 만들고 암호화·거부·복원을 검증한다."""

from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from time import monotonic
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    started = monotonic()
    endpoint = os.environ.get("DOCKER_HOST") or subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True).strip()
    if not endpoint.startswith(("unix://", "npipe://")) or (
            os.environ.get("DOCKER_HOST") and os.environ.get("DOCKER_CONTEXT")):
        raise SystemExit("LOCAL_DOCKER_REQUIRED")
    project = "coriops-backup-check-" + uuid4().hex[:10]
    base = Path(tempfile.gettempdir()).resolve()
    if base.is_relative_to(ROOT):
        raise SystemExit("EXTERNAL_TEMP_DIRECTORY_REQUIRED")
    work = Path(tempfile.mkdtemp(prefix=project, dir=base))
    keys, archive = work / "keys", work / "archives"
    keys.mkdir()
    archive.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CORIOPS_", "PG", "COMPOSE_"))}
    env.update(CORIOPS_APP_PASSWORD=secrets.token_hex(24), CORIOPS_BACKUP_PASSWORD=secrets.token_hex(24),
               CORIOPS_BACKUP_TEST_PASSWORD=secrets.token_hex(24),
               CORIOPS_BACKUP_TEST_KEYS=str(keys), CORIOPS_BACKUP_TEST_DIR=str(archive),
               # Linux bind mount의 소유자와 맞춘다. Docker Desktop은 호스트 UID가 없다.
               CORIOPS_BACKUP_TEST_UID=str(getattr(os, "getuid", lambda: 0)()),
               CORIOPS_BACKUP_TEST_GID=str(getattr(os, "getgid", lambda: 0)()))
    command = ["docker", "compose", "--env-file", os.devnull, "-p", project, "-f", str(ROOT / "docker-compose.backup-test.yml")]

    def run(*args, success=True, expected_error=None, stdin=""):
        result = subprocess.run([*command, *args], cwd=ROOT, env=env, capture_output=True, text=True,
                                input=stdin, encoding="utf-8")
        if success and result.returncode:
            # 컨테이너 오류 원문·인수·개인키를 호스트 로그로 전달하지 않는다.
            step = next((v for v in args if v.startswith("scripts.") or v in ("backup", "restore-test")), args[0])
            reason = next((s for s in result.stderr.splitlines() if s.startswith("HOLD_EXCEL: ")
                           and s[12:].replace("_", "").isalpha() and s.isascii() and len(s) <= 60), "")
            raise RuntimeError("BACKUP_REHEARSAL_STEP_FAILED: " + step + " " + reason)
        if not success and result.returncode == 0:
            raise RuntimeError("BACKUP_REHEARSAL_EXPECTED_REJECTION")
        if expected_error and expected_error not in result.stderr + result.stdout:
            raise RuntimeError("BACKUP_REHEARSAL_UNEXPECTED_REJECTION")
        return result.stdout.strip()

    target = ["-e", "PGHOST=restore", "-e", "PGDATABASE=coriops_restore_test"]

    supplement = ["-e", "PGHOST=restore", "-e", "PGDATABASE=trial_supplement_restore_test"]

    def reader(*args, destination=(), stdin="", expected_error=None):
        env["PGPASSWORD"] = env["CORIOPS_BACKUP_PASSWORD"]
        return run("run", "--rm", "-T", *destination, "-e", "PGUSER=nexus_backup",
                   "-e", "PGPASSWORD", "check", "python", "-m", *args, stdin=stdin,
                   success=expected_error is None, expected_error=expected_error)

    def empty_target():
        if run(*restore, "archive", "check-empty") != "RESTORE_TARGET_EMPTY":
            raise RuntimeError("TARGET_CHANGED")

    def verify_copy(restored):
        if json.loads(reader("scripts.backup_check", "snapshot", destination=target if restored else ())) != baseline:
            raise RuntimeError("DATABASE_BASELINE_MISMATCH")
        if reader("scripts.audit_checkpoint", "compare", destination=target if restored else (), stdin=anchor) != "MATCH":
            raise RuntimeError("EXTERNAL_ANCHOR_MISMATCH")

    def reject_existing_objects():
        # 각 대상은 별도 서버의 새 DB다. 기존 객체를 치우고 같은 DB에 다시 복원하지 않는다.
        for kind, ddl in (
            ("function", "CREATE FUNCTION marker() RETURNS int LANGUAGE sql AS 'SELECT 1'"),
            ("type", "CREATE TYPE marker AS ENUM ('synthetic')"),
            ("schema", "CREATE SCHEMA marker"),
        ):
            database = f"{kind}_restore_test"
            run("exec", "-T", "refuse", "createdb", "-U", "backup_demo", database)
            env["PGPASSWORD"] = env["CORIOPS_BACKUP_TEST_PASSWORD"]
            refused = ["run", "--rm", "-e", "PGHOST=refuse", "-e", f"PGDATABASE={database}",
                       "-e", "PGUSER=backup_demo", "-e", "PGPASSWORD", "-v", f"{keys}:/keys:ro", "archive"]
            run(*refused, "check-empty")
            run("exec", "-T", "refuse", "psql", "-X", "-U", "backup_demo", "-d", database,
                "-v", "ON_ERROR_STOP=1", "-c", ddl)

            def fingerprint():
                # 덤프는 파이프 안에서만 처리하고 매번 달라지는 psql 제한 키 줄은 제외한다.
                return run("exec", "-T", "refuse", "sh", "-ec",
                           r"""set -o pipefail
                           pg_dump -U backup_demo -d "$1" --schema-only |
                               sed '/^\\restrict /d; /^\\unrestrict /d' | sha256sum""", "sh", database)

            before = fingerprint()
            for args in (["check-empty"], ["restore-test", filename]):
                run(*refused, *args, success=False, expected_error="RESTORE_TARGET_NOT_EMPTY")
            if fingerprint() != before:
                raise RuntimeError("REJECTED_TARGET_CHANGED")
            verify_copy(False)

    try:
        run("build", "keys", "check")
        run("up", "-d", "--wait", "source", "restore", "refuse")
        run("run", "--rm", "keys")
        run("run", "--rm", "keys", "age-keygen", "-o", "/keys/wrong.key")
        env["CORIOPS_BACKUP_TEST_RECIPIENT"] = run("run", "--rm", "keys", "age-keygen", "-y", "/keys/identity.key")
        run("run", "--rm", "prepare", "python", "-m", "scripts.role_smoke")
        output = json.loads(run("run", "--rm", "-T", "check", "python", "-m", "scripts.backup_seed"))
        # 쓰기를 멈춘 합성 원본에서 서로 다른 연결로 수집하고 호스트 메모리에만 둔다.
        baseline = json.loads(reader("scripts.backup_check", "snapshot"))
        run("run", "--rm", "check", "python", "-m", "scripts.backup_check", "app")
        anchor = reader("scripts.audit_checkpoint", "issue")
        cutoff = datetime.now(timezone.utc).isoformat()
        backup_start = monotonic()
        filename = run("run", "--rm", "archive", "backup").splitlines()[-1]
        backup_seconds = round(monotonic() - backup_start, 2)
        sealed = archive / filename
        if sealed.parent != archive or sealed.suffix != ".age" or not sealed.is_file():
            raise RuntimeError("BACKUP_REHEARSAL_OUTPUT_INVALID")
        data = sealed.read_bytes()
        if (not data.startswith(b"age-encryption.org/v1\n") or b"T-BACKUP0001" in data
                or sha256(data).hexdigest() != (archive / (filename + ".sha256")).read_text().split()[0]):
            raise RuntimeError("BACKUP_REHEARSAL_NOT_ENCRYPTED")
        reject_existing_objects()
        env["PGPASSWORD"] = env["CORIOPS_BACKUP_TEST_PASSWORD"]
        restore = ["run", "--rm", *target, "-e", "PGUSER=backup_demo", "-e", "PGPASSWORD",
                   "-v", f"{keys}:/keys:ro"]
        empty_target()
        run(*restore, "-e", "CORIOPS_ALLOW_SYNTHETIC_RESTORE=0", "archive", "restore-test", filename,
            success=False, expected_error="RESTORE_NOT_ALLOWED")
        run("run", "--rm", "archive", "restore-test", filename, success=False, expected_error="RESTORE_TEST_DB_REQUIRED")
        run(*restore, "-e", "AGE_IDENTITY_PATH=/keys/wrong.key", "archive", "restore-test", filename,
            success=False, expected_error="no identity matched")
        empty_target()
        corrupt = archive / "coriops_corrupt.age"
        modified = bytearray(data)
        modified[len(modified) // 2] ^= 1
        corrupt.write_bytes(modified)
        run(*restore, "archive", "restore-test", corrupt.name, success=False, expected_error="failed to decrypt")
        empty_target()
        restore_start = monotonic()
        run(*restore, "archive", "restore-test", filename)
        restore_seconds = round(monotonic() - restore_start, 2)
        run("run", "--rm", *target, "prepare", "python", "-m", "scripts.role_smoke", "restore")

        verify_copy(True)
        run("run", "--rm", *target, "check", "python", "-m", "scripts.backup_check", "app")
        if run("run", "--rm", *target, "prepare", "python", "-m", "scripts.role_smoke",
               "probe-triggers") != "OWNER_TRIGGER_ROLLBACK_OK":
            raise RuntimeError("OWNER_TRIGGER_PROBE_FAILED")
        verify_copy(True)
        verified_seconds = round(monotonic() - restore_start, 2)
        wrong_anchor = dict(json.loads(anchor), last_hash="0" * 64)
        reader("scripts.audit_checkpoint", "compare", destination=target, stdin=json.dumps(wrong_anchor),
               expected_error="MISMATCH")
        env["PGPASSWORD"] = env["CORIOPS_BACKUP_TEST_PASSWORD"]
        run(*restore, "archive", "restore-test", filename, success=False, expected_error="RESTORE_TARGET_NOT_EMPTY")
        verify_copy(True)
        verify_copy(False)
        # 오류 주입은 기준 대조를 마친 복원본의 일회용 사본에만 수행한다.
        for case in ("date", "duplicate", "reference", "bottles", "retry", "lab", "supplement", "output"):
            run("exec", "-T", "restore", "createdb", "-U", "backup_demo", "-T", "coriops_restore_test",
                f"trial_{case}_restore_test")
        output_trial = ["-e", "PGHOST=restore", "-e", "PGDATABASE=trial_output_restore_test"]
        if run("run", "--rm", "-T", *output_trial, "-e", "CORIOPS_BACKUP_PASSWORD", "check", "python", "-m",
               "scripts.backup_output", stdin=json.dumps(output)) != "OUTPUT_TRIAL_OK":
            raise RuntimeError("RESTORED_OUTPUT_TRIAL_FAILED")
        context = json.dumps({"anchor": anchor, "tables": baseline["tables"]})
        if run("run", "--rm", "-T", *target, "-e", "CORIOPS_BACKUP_PASSWORD", "check", "python", "-m",
               "scripts.backup_recovery_trials", stdin=context) != "RECOVERY_TRIALS_OK":
            raise RuntimeError("RECOVERY_TRIALS_FAILED")
        verify_copy(True)
        if run("run", "--rm", "-T", *supplement, "check", "python", "-m", "scripts.backup_recovery",
               stdin=context) != "SUPPLEMENTED":
            raise RuntimeError("SUPPLEMENT_FAILED")
        if reader("scripts.backup_recovery", destination=supplement, stdin=anchor) != "HOLD_EXCEL":
            raise RuntimeError("RECOVERY_RECHECK_FAILED")
        if reader("scripts.audit_checkpoint", "compare", destination=supplement, stdin=anchor) != "APPENDED":
            raise RuntimeError("RECOVERY_AUDIT_MISSING")
        verify_copy(False)
        verify_copy(True)
        result = dict(correction_events_verified=baseline["correction_events_verified"],
                      correction_negative_controls=baseline["correction_negative_controls"],
                      held_critical_report_verified=True, lab_reviews_verified=baseline["lab_receipts_verified"],
                      lab_holds_verified=baseline["tables"]["lab_holds"][0], lab_negative_controls=7, lab_closures_verified=4,
                      lab_requests_verified=baseline["lab_receipts_verified"], lab_alerts_verified=True,
                      critical_pending=baseline["critical_pending"], interrupted_review_resumed=True,
                      partial_reports_rejected=True, premature_checks_rejected=True, baseline_unchanged=True,
                      counts=baseline["counts"], lab_rows=baseline["counts"]["LAB"], business_preserved=True,
                      verified_owners=dict(Counter(row[0] for row in baseline["owners"])),
                      append_only_triggers_ok=True, owner_trigger_rollback_ok=True,
                      function_type_schema_rejected=True, function_acl_ok=True,
                      access_chain_ok=True, supplement_audit_ok=True, recovery_rollback_ok=True, wrong_anchor_rejected=True,
                      export_rows=baseline["tables"]["ledger_exports"][0],
                      access_rows=json.loads(anchor)["count"], legacy_export_preserved=True, external_anchor="MATCH",
                      restored_output_without_file_held=True, restored_output_trial=True,
                      recovery_point_utc=cutoff, backup_seconds=backup_seconds, restore_seconds=restore_seconds,
                      restore_and_verify_seconds=verified_seconds, recovery="HOLD_EXCEL")
        result.update(role_checks=True, encrypted=True, wrong_key_rejected=True, tamper_rejected=True, nonempty_target_rejected=True,
                      explicit_restore_opt_in=True, synthetic_database_guard=True)
    finally:
        try:
            run("down", "--timeout", "5")
        finally:
            # 삭제 직전 실제 절대 경로가 이번 리허설 디렉터리 안인지 다시 확인한다.
            if work.resolve().parent != base or work.is_symlink():
                raise RuntimeError("TEMP_PATH_CHANGED")
            shutil.rmtree(work)
    result["rehearsal_seconds"] = round(monotonic() - started, 2)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
