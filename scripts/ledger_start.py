"""호스트 전용. 승인 폴더와 일치할 때에만 앱에 출력 경로를 연결한다."""

import argparse
import json
import os
from pathlib import Path
import stat
import subprocess

import yaml

from app.kernel.export_path import inside_directory, local_directory


ROOT = Path(__file__).resolve().parents[1]


def forbidden_components() -> list[str]:
    policy = yaml.safe_load((ROOT / "config/security.yaml").read_text(encoding="utf-8"))
    return policy["backup"]["forbidden_path_components"]


def approved_folder(approval: Path) -> Path:
    forbidden = forbidden_components()
    parent = local_directory(approval.parent, forbidden)
    if (approval.is_symlink() or not approval.is_file()
            or getattr(approval.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("INVALID_APPROVAL")
    lines = approval.read_text(encoding="utf-8-sig").splitlines()
    if len(lines) != 1:
        raise ValueError("INVALID_APPROVAL")
    folder = local_directory(Path(lines[0]), forbidden)
    if inside_directory(parent, folder):
        raise ValueError("APPROVAL_INSIDE_EXPORT_DIRECTORY")
    return folder


def export_override(directory: str, approval: Path) -> dict:
    folder = approved_folder(approval)
    if str(folder) != directory:
        raise ValueError("EXPORT_DIRECTORY_NOT_APPROVED")
    # 로컬 Docker가 경로를 자동 생성하거나 상대 경로로 재해석하지 않도록 한다.
    ledger = {"environment": {"CORIOPS_EXPORT_DIR": "/exports"},
              "volumes": [{"type": "bind", "source": str(folder), "target": "/exports",
                           "bind": {"create_host_path": False}}]}
    if hasattr(os, "getuid"):
        ledger["user"] = f"{os.getuid()}:{os.getgid()}"
    return {"services": {"ledger": ledger}}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--approval", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    args = parser.parse_args()
    endpoint = os.environ.get("DOCKER_HOST") or subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True).strip()
    if not endpoint.startswith(("unix://", "npipe://")) or (
            os.environ.get("DOCKER_HOST") and os.environ.get("DOCKER_CONTEXT")):
        raise SystemExit("LOCAL_DOCKER_REQUIRED")
    compose = ["docker", "compose", "--env-file", str(args.env_file), "-f", "docker-compose.ledger.yml"]
    # Compose가 읽은 실제 설정과 별도 승인 파일을 비교한다. 설정 원문은 출력하지 않는다.
    config = json.loads(subprocess.check_output([*compose, "config", "--format", "json"], cwd=ROOT))
    try:
        directory = config["x-export-directory"]
        export_override(directory, args.approval)
        original = Path(directory).stat()
        subprocess.run([*compose, "build", "ledger"], cwd=ROOT, check=True)
        # 빌드 중 승인 변경·링크 교체가 있어도 이전 검사 결과를 재사용하지 않는다.
        override = export_override(directory, args.approval)
        if not os.path.samestat(original, Path(directory).stat()):
            raise ValueError("EXPORT_DIRECTORY_CHANGED")
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit("EXPORT_DIRECTORY_REJECTED") from None
    subprocess.run([*compose, "-f", "-", "up", "--no-build", "-d", "--wait", "--wait-timeout", "120"],
                   cwd=ROOT, input=json.dumps(override), text=True, check=True)


if __name__ == "__main__":
    main()
