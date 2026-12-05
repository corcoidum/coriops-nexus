"""PDF 텍스트 추출의 격리 경계. stdin/stdout만 쓰며 원문·오류를 파일·로그에 남기지 않는다."""

import json
import logging
from pathlib import Path
import sys

import yaml


CONFIG = Path(__file__).resolve().parents[3] / "config/lab_pdf.yaml"
# Windows Job Object 핸들. 닫히지 않게 프로세스가 끝날 때까지 잡아 둔다.
_job_handle = None


def load_limits() -> dict:
    return yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["limits"]


def apply_limits(limits: dict) -> str:
    """운영체제별 메모리·CPU 제한을 건다. 적용한 방식을 돌려준다.

    Linux는 rlimit, Windows는 Job Object를 쓴다. 제한 장치가 없거나 거부되면(macOS의 RLIMIT_AS 등)
    "none"을 돌려주고 추출은 계속한다. 이때는 부모의 시간제한과 크기·페이지·글자 수 제한만 남는다.
    """
    memory = limits["memory_megabytes"] * 1024 * 1024
    seconds = limits["timeout_seconds"]
    if sys.platform == "win32":
        return "job" if _windows_job(memory, seconds) else "none"
    try:
        import resource
    except ImportError:
        return "none"
    applied = False
    for name, value in (("RLIMIT_AS", memory), ("RLIMIT_CPU", seconds)):
        kind = getattr(resource, name, None)
        if kind is None:
            continue
        try:
            _, hard = resource.getrlimit(kind)
            if hard != resource.RLIM_INFINITY:
                value = min(value, hard)
            resource.setrlimit(kind, (value, value))
            applied = True
        except (ValueError, OSError):
            continue
    return "rlimit" if applied else "none"


def _windows_job(memory: int, seconds: int) -> bool:
    """표준 라이브러리 ctypes로 자기 프로세스를 메모리·CPU 시간 제한 Job Object에 넣는다."""
    global _job_handle
    try:
        import ctypes
        from ctypes import wintypes

        class BasicLimit(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOperationCount", "WriteOperationCount",
                        "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimit), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return False
        info = ExtendedLimit()
        # PROCESS_TIME(0x2) | PROCESS_MEMORY(0x100) | DIE_ON_UNHANDLED_EXCEPTION(0x400: 오류 대화상자 없이 종료)
        info.BasicLimitInformation.LimitFlags = 0x2 | 0x100 | 0x400
        info.BasicLimitInformation.PerProcessUserTimeLimit = seconds * 10_000_000  # 100ns 단위
        info.ProcessMemoryLimit = memory
        if not kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            return False
        if not kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()):
            return False
        _job_handle = job
        return True
    except (AttributeError, OSError, ValueError, ImportError):
        return False


def main() -> int:
    limits = load_limits()
    try:
        apply_limits(limits)
        from app.demo_server import block_outbound_sockets
        block_outbound_sockets()
        from io import BytesIO
        from pypdf import PdfReader
        logging.disable(logging.CRITICAL)
        data = sys.stdin.buffer.read(limits["maximum_upload_bytes"] + 1)
        if len(data) > limits["maximum_upload_bytes"] or not data.startswith(b"%PDF-"):
            return 2
        reader = PdfReader(BytesIO(data), strict=True)
        if reader.is_encrypted or len(reader.pages) > limits["maximum_pages"]:
            return 2
        parts = []
        size = 0
        for page in reader.pages:
            content = page.extract_text(extraction_mode="layout") or ""
            size += len(content)
            if size > limits["maximum_text_characters"]:
                return 2
            parts.append(content)
        if not any(part.strip() for part in parts):
            return 2
        sys.stdout.write(json.dumps({"text": "\n".join(parts)}))
        return 0
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
