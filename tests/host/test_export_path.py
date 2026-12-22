"""호스트 승인 경로를 임시 폴더에서 확인한다. Windows에서는 실제 junction을 만든다."""

import os
import subprocess

import pytest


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
