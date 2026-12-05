"""PDF 추출 작업자의 운영체제별 제한과 실행 위치. 합성 PDF만 쓰며 DB가 필요 없다."""

import subprocess
import sys

import pytest

from app.kernel.web import UserError
from app.modules.screening_lab import pdf_assist, pdf_worker
from app.modules.screening_lab.pdf_assist import extract_pdf, parse_text
from pdf_helpers import pdf_bytes


LIMITS = pdf_worker.load_limits()


def run_worker_code(code: str, data: bytes = b"") -> subprocess.CompletedProcess:
    # 제한은 시험 프로세스가 아니라 새 프로세스에만 건다.
    return subprocess.run([sys.executable, "-c", code], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, cwd=pdf_assist.ROOT, timeout=60, check=False)


def test_extraction_works_on_this_platform():
    parsed = parse_text(extract_pdf(pdf_bytes(), LIMITS))
    assert parsed.identity["patient_name"] == "테스트PDF"
    assert parsed.rows == (("AST", "52", "H"),)


def test_platform_limit_is_applied_in_worker_process():
    code = ("from app.modules.screening_lab import pdf_worker as w\n"
            "print(w.apply_limits(w.load_limits()))\n"
            "try:\n    bytearray(1024 ** 3)\nexcept MemoryError:\n    print('memory-limited')\n")
    result = run_worker_code(code)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.decode().split()
    if sys.platform == "win32":
        assert lines == ["job", "memory-limited"]
    elif sys.platform.startswith("linux"):
        assert lines == ["rlimit", "memory-limited"]
    else:
        # macOS는 RLIMIT_AS를 거부할 수 있다. 실패하지 않고 다른 제한으로 계속하는지만 본다.
        assert lines[0] in {"rlimit", "none"}


def test_missing_limit_mechanism_falls_back_without_failing(monkeypatch):
    # resource 모듈이 없는 환경(Windows 등)과 Job Object 실패를 흉내 낸다. 실제 제한은 걸지 않는다.
    monkeypatch.setitem(sys.modules, "resource", None)
    monkeypatch.setattr(sys, "platform", "linux")
    assert pdf_worker.apply_limits(LIMITS) == "none"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(pdf_worker, "_windows_job", lambda memory, seconds: False)
    assert pdf_worker.apply_limits(LIMITS) == "none"


def test_worker_extracts_without_resource_module():
    code = ("import sys\nsys.modules['resource'] = None\n"
            "from app.modules.screening_lab import pdf_worker as w\n"
            "w._windows_job = lambda memory, seconds: False\n"
            "assert w.apply_limits(w.load_limits()) == 'none'\n"
            "raise SystemExit(w.main())\n")
    result = run_worker_code(code, pdf_bytes())
    assert result.returncode == 0, result.stderr
    assert "T-PDF0001" in result.stdout.decode()


def test_unreadable_pdf_keeps_same_message_without_limits():
    code = ("import sys\nsys.modules['resource'] = None\n"
            "from app.modules.screening_lab import pdf_worker as w\n"
            "w._windows_job = lambda memory, seconds: False\n"
            "raise SystemExit(w.main())\n")
    assert run_worker_code(code, b"%PDF-broken").returncode == 2
    with pytest.raises(UserError) as error:
        extract_pdf(pdf_bytes(blank=True), LIMITS)
    assert error.value.status_code == 422 and str(error.value).startswith("PDF를 안전하게 읽지 못했습니다.")


def test_extraction_works_when_server_starts_outside_repo(tmp_path, monkeypatch):
    calls = []
    original = subprocess.run

    def spy(*args, **kwargs):
        calls.append(kwargs.get("cwd"))
        return original(*args, **kwargs)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(subprocess, "run", spy)
    assert "T-PDF0001" in extract_pdf(pdf_bytes(), LIMITS)
    assert calls == [pdf_assist.ROOT] and (pdf_assist.ROOT / "app" / "modules").is_dir()
