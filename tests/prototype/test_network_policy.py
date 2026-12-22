"""업무 PC 접속 대역 제한(고시 제6조①1호)의 주소 판정. DB 모드 연결 시험은 test_auth_access_log.py에 있다."""

from __future__ import annotations

from ipaddress import ip_network

import pytest
from starlette.datastructures import Headers
import yaml

from app.kernel.network import DEFAULT_CONFIG, NetworkPolicy


POLICY = NetworkPolicy(allowed=(ip_network("192.168.0.0/24"), ip_network("127.0.0.0/8")),
                       trusted_proxies=(ip_network("10.9.0.2/32"),))


@pytest.mark.parametrize(("address", "allowed"), [
    ("192.168.0.20", True), ("127.0.0.1", True), ("192.168.1.20", False), ("10.0.0.5", False),
    ("testclient", False), ("", False), ("unknown", False),
])
def test_only_listed_networks_are_allowed(address, allowed):
    assert POLICY.allows(address) is allowed


def test_forwarded_header_from_untrusted_peer_is_ignored():
    # 외부 PC가 헤더로 원내 주소를 사칭해도 실제 접속 주소로 판정한다.
    assert POLICY.client_ip("10.0.0.5", "192.168.0.20") == "10.0.0.5"


def test_trusted_proxy_uses_rightmost_untrusted_hop():
    assert POLICY.client_ip("10.9.0.2", "8.8.8.8, 192.168.0.20") == "192.168.0.20"
    assert POLICY.client_ip("10.9.0.2", None) == "10.9.0.2"


def test_default_config_keeps_server_pc_and_rejects_internet():
    policy = NetworkPolicy.load()
    assert policy.allows("127.0.0.1") and policy.allows("::1")
    assert not policy.allows("8.8.8.8")
    assert policy.trusted_proxies == ()


@pytest.mark.parametrize(("key", "value"), [
    ("host", ""), ("host", "*.test"), ("host", "nexus.test:8000"), ("host", "localhost"),
    ("trusted_proxy_cidrs", []), ("trusted_proxy_cidrs", ["198.51.100.0/24"]),
    ("trusted_proxy_cidrs", ["198.51.100.1/32"]), ("trusted_proxy_cidrs", ["192.0.2.20/32"]),
    ("allowed_client_cidrs", None), ("allowed_client_cidrs", []), ("allowed_client_cidrs", ["::/0"]),
    ("allowed_client_cidrs", ["0.0.0.0/0"]), ("allowed_client_cidrs", ["198.51.100.2/32"]),
    ("allowed_client_cidrs", ["192.0.2.1/32"]), ("allowed_client_cidrs", ["192.0.2.20/28"]),
])
def test_rehearsal_rejects_unsafe_config(monkeypatch, tmp_path, key, value):
    monkeypatch.setenv("CORIOPS_NETWORK_MODE", "https-rehearsal")
    config = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    config["https_rehearsal"][key] = value
    path = tmp_path / "security.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(ValueError):
        NetworkPolicy.load(path)


def test_rehearsal_has_no_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("CORIOPS_NETWORK_MODE", "typo")
    with pytest.raises(ValueError):
        NetworkPolicy.load()
    monkeypatch.setenv("CORIOPS_NETWORK_MODE", "https-rehearsal")
    config = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    path = tmp_path / "security.yaml"
    for section, key, value in [(config["retention"], "live_data_enabled", True),
                                (config["authentication"]["cookies"], "secure", False),
                                (config, "https_rehearsal", None)]:
        original = section.pop(key)
        if value is not None:
            section[key] = value
        path.write_text(yaml.safe_dump(config), encoding="utf-8")
        with pytest.raises((ValueError, KeyError)):
            NetworkPolicy.load(path)
        section[key] = original


@pytest.mark.parametrize("name", ["host", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-for", "origin"])
def test_rehearsal_requires_exactly_one_header_on_post(monkeypatch, name):
    monkeypatch.setenv("CORIOPS_NETWORK_MODE", "https-rehearsal")
    policy = NetworkPolicy.load()
    headers = Headers({"host": "nexus.test", "x-forwarded-host": "nexus.test", "x-forwarded-proto": "https",
                       "x-forwarded-for": "192.0.2.20", "origin": "https://nexus.test"})
    peer = "198.51.100.2"
    assert policy.evaluate(peer, headers, "POST") == ("192.0.2.20", True)
    duplicate = headers.mutablecopy()
    duplicate.append(name, headers[name])
    assert not policy.evaluate(peer, duplicate, "POST")[1]
    del duplicate[name]
    assert not policy.evaluate(peer, duplicate, "POST")[1]
