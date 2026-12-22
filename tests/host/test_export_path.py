"""호스트 승인 경로를 임시 폴더에서 확인한다. Windows에서는 실제 junction을 만든다."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import ledger_start
from scripts.audit_checkpoint import store


CHECKPOINT = json.dumps({"count": 1, "last_hash": "a" * 64})


def test_host_approval_is_separate_exact_and_only_mounts_the_approved_directory(tmp_path):
    from scripts.ledger_start import export_override

    folder = tmp_path / "exports"
    folder.mkdir()
    approval = tmp_path / "approval.txt"
    approval.write_text(str(folder), encoding="utf-8")
    ledger = export_override(str(folder), approval)["services"]["ledger"]
    assert ledger["environment"] == {"CORIOPS_EXPORT_DIR": "/exports"}
    assert ledger["volumes"] == [{"type": "bind", "source": str(folder), "target": "/exports",
                                  "bind": {"create_host_path": False}}]
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ValueError):
        export_override(str(other), approval)
    internal = folder / "approval.txt"
    internal.write_text(str(folder), encoding="utf-8")
    with pytest.raises(ValueError):
        export_override(str(folder), internal)
    link = tmp_path / "link"
    (other / "exports").mkdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(other)], check=True)
    else:
        link.symlink_to(other, target_is_directory=True)
    # 승인 파일 또는 체크포인트의 부모가 링크·junction인 경우도 거부한다.
    (other / "approval.txt").write_text(str(folder), encoding="utf-8")
    with pytest.raises(ValueError):
        export_override(str(folder), link / "approval.txt")
    with pytest.raises(ValueError):
        store(link / "audit.json", CHECKPOINT, approval)
    assert not (other / "audit.json").exists()
    for invalid in [link / "exports", tmp_path / "other" / ".." / "exports", tmp_path / "missing",
                    "relative", "//server/share"]:
        approval.write_text(str(invalid), encoding="utf-8")
        with pytest.raises((ValueError, OSError)):
            export_override(str(invalid), approval)


@pytest.mark.parametrize("name", ["OneDrive - 합성", "GOOGLE  Drive", "Dropbox", "CloudStorage", "iCloud", "MYBOX"])
def test_approved_sync_parent_still_rejected(tmp_path, name):
    from scripts.ledger_start import export_override

    folder = tmp_path / name / "exports"
    folder.mkdir(parents=True)
    approval = tmp_path / "approved.txt"
    approval.write_text(str(folder), encoding="utf-8")
    with pytest.raises(ValueError, match="SYNC_DIRECTORY"):
        export_override(str(folder), approval)


def _reject_before_mount(monkeypatch, folder, approval):
    # 실제 Docker 호출 없이 검사 실패가 build/up까지 도달하지 않는지 확인한다.
    monkeypatch.setattr(sys, "argv", ["ledger_start", "--approval", str(approval)])
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", "unix:///synthetic")
    monkeypatch.setattr(subprocess, "check_output",
                        lambda *a, **kw: json.dumps({"x-export-directory": str(folder)}))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected build or mount"))
    with pytest.raises(SystemExit, match="EXPORT_DIRECTORY_REJECTED"):
        ledger_start.main()


@pytest.mark.parametrize("nested", [False, True])
def test_approval_and_checkpoint_reject_output_tree_and_case_alias(tmp_path, monkeypatch, nested):
    exports = tmp_path / "CaseExports"
    exports.mkdir()
    approval = tmp_path / "trusted.txt"
    approval.write_text(str(exports), encoding="utf-8")
    alias = tmp_path / "caseexports"
    candidates = [exports]
    if alias.exists():
        assert exports.samefile(alias)
        candidates.append(alias)
    for folder in candidates:
        parent = folder / "child" if nested else folder
        parent.mkdir(exist_ok=True)
        unsafe = parent / "approval.txt"
        unsafe.write_text(str(exports), encoding="utf-8")
        _reject_before_mount(monkeypatch, exports, unsafe)
        with pytest.raises(ValueError):
            store(parent / "audit.json", CHECKPOINT, approval)
        assert not (parent / "audit.json").exists()


def test_unknown_identity_fails_closed(tmp_path, monkeypatch):
    exports = tmp_path / "exports"
    exports.mkdir()
    approval = tmp_path / "approved.txt"
    approval.write_text(str(exports), encoding="utf-8")
    separate = tmp_path / "media"
    separate.mkdir()
    original = Path.samefile

    inaccessible = approval.parent

    def unknown(self, other):
        if self == inaccessible:
            raise PermissionError("synthetic")
        return original(self, other)

    monkeypatch.setattr(Path, "samefile", unknown)
    _reject_before_mount(monkeypatch, exports, approval)
    inaccessible = separate
    with pytest.raises(ValueError, match="DIRECTORY_IDENTITY_UNKNOWN"):
        store(separate / "audit.json", CHECKPOINT, approval)
    assert not list(separate.iterdir())


def test_checkpoint_rejects_repository_alias_and_sync_but_accepts_separate_media(tmp_path, monkeypatch):
    exports = tmp_path / "exports"
    exports.mkdir()
    approval = tmp_path / "approval.txt"
    approval.write_text(str(exports), encoding="utf-8")
    repo = tmp_path / "SyntheticRepo"
    (repo / "config").mkdir(parents=True)
    policy = repo / "config/security.yaml"
    policy.write_text("backup:\n  forbidden_path_components: [OneDrive, SyntheticSync]\n", encoding="utf-8")
    monkeypatch.setattr(ledger_start, "ROOT", repo)
    parents = [repo, repo / "nested", tmp_path / "OneDrive - 합성" / "child", tmp_path / "SyntheticSync"]
    alias = tmp_path / "syntheticrepo"
    if alias.exists():
        assert alias.samefile(repo)
        parents.append(alias / "child")
    for parent in parents:
        parent.mkdir(parents=True, exist_ok=True)
        with pytest.raises(ValueError):
            store(parent / "audit.json", CHECKPOINT, approval)
        assert not (parent / "audit.json").exists()
    separate = tmp_path / "media"
    separate.mkdir()
    store(separate / "audit.json", CHECKPOINT, approval)
    assert json.loads((separate / "audit.json").read_text()) == json.loads(CHECKPOINT)


@pytest.mark.parametrize("name", ["My Drive", "내 드라이브", "Shared drives", "공유 드라이브"])
def test_drive_names_block_approval_export_and_checkpoint_before_use(tmp_path, monkeypatch, name):
    synced = tmp_path / name / "nested"
    synced.mkdir(parents=True)
    exports = tmp_path / "exports"
    exports.mkdir()
    media = tmp_path / "media"
    media.mkdir()
    trusted = tmp_path / "approved.txt"
    trusted.write_text(str(exports), encoding="utf-8")
    unsafe = synced / "approved.txt"
    unsafe.write_text(str(exports), encoding="utf-8")
    bad_export = tmp_path / "other.txt"
    bad_export.write_text(str(synced), encoding="utf-8")
    before = set(tmp_path.rglob("*"))
    for folder, approval in [(exports, unsafe), (synced, bad_export)]:
        _reject_before_mount(monkeypatch, folder, approval)
        with pytest.raises(ValueError, match="SYNC_DIRECTORY"):
            store(media / "blocked.json", CHECKPOINT, approval)
    with pytest.raises(ValueError, match="SYNC_DIRECTORY"):
        store(synced / "checkpoint.json", CHECKPOINT, trusted)
    assert set(tmp_path.rglob("*")) == before

    config = ledger_start.export_override(str(exports), trusted)
    assert config["services"]["ledger"]["volumes"][0]["source"] == str(exports)
    store(media / "checkpoint.json", CHECKPOINT, trusted)
    assert json.loads((media / "checkpoint.json").read_text()) == json.loads(CHECKPOINT)
