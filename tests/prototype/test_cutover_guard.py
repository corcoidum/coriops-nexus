"""4B 합성 전환. Docker 관측값 하나만 달라져도 설정 전달과 DB 열기 전에 멈춰야 한다."""

import json
from unittest.mock import Mock

import pytest

from scripts import cutover_cases as cases
from scripts import cutover_guard as guard


IMAGE = "sha256:" + "1" * 64
OLD = {guard.OLD: "a" * 64, guard.MAIN: "b" * 64}
EXITED = dict(Status="exited", Running=False, Pid=0, OOMKilled=False, Error="", ExitCode=0)


@pytest.mark.parametrize("change,code", [
    ("commit", "IMAGE_MISMATCH"), ("id", "IMAGE_MISMATCH"), ("missing", "IMAGE_UNKNOWN"),
    ("extra", "UNEXPECTED_CONTAINER"), ("state", "CONTAINER_UNKNOWN"),
    ("pid", "OLD_APP_NOT_STOPPED"), ("restarting", "OLD_APP_NOT_STOPPED"), ("client", "CLIENT_CONNECTED"),
])
def test_no_open_or_configuration_when_evidence_disagrees(monkeypatch, change, code):
    r = Mock(project="synthetic", images={"pr35": IMAGE}, env={})
    r.compose.return_value.stdout = IMAGE
    services = {"db-guard", "admin-guard", "reader-guard"}
    r.local.return_value = "nexus_app@local" if change == "client" else ""

    def inspect(kind, reference, fields):
        if kind == "container":
            if change == "state":
                raise guard.GuardStop("CONTAINER_UNKNOWN")
            if change == "pid":
                return json.dumps(dict(EXITED, Pid=1))
            return json.dumps(dict(EXITED, Status="restarting") if change == "restarting" else EXITED)
        if kind == "network":
            return json.dumps(dict.fromkeys(services | ({"unlisted"} if change == "extra" else set())))
        if change == "missing":
            raise guard.GuardStop("IMAGE_UNKNOWN")
        image = "sha256:" + "2" * 64 if change == "id" else IMAGE
        return image + " " + (cases.OLD_COMMIT if change == "commit" else cases.NEW_COMMIT)

    monkeypatch.setattr(guard, "identity", lambda r, service: OLD.get(service, service))
    monkeypatch.setattr(guard, "inspect", inspect)
    with pytest.raises(guard.GuardStop, match=f"^{code}$"):
        guard.advance(r, OLD, "open", dict(version=guard.VERSION, to=guard.VERSION))
    r.done.assert_not_called()
    r.up.assert_not_called()
    assert not r.env
