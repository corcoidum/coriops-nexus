"""업무 PC 접속 대역 제한. 업무 모듈을 알지 못하며 config/security.yaml의 network 값을 따른다.

「개인정보의 안전성 확보조치 기준」 제6조①: 접속 권한을 IP 주소 등으로 제한하고(1호),
접속한 IP 주소를 분석해 유출 시도를 탐지한다(2호). 거부는 접속기록(DENIED)에 남긴다.
"""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address, ip_network
import os
from pathlib import Path
import re

from starlette.datastructures import Headers
import yaml


DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "security.yaml"
type Network = IPv4Network | IPv6Network


def _contains(networks: tuple[Network, ...], address: str) -> bool:
    try:
        parsed = ip_address(address)
    except ValueError:
        return False
    return any(parsed in network for network in networks)


@dataclass(frozen=True)
class NetworkPolicy:
    allowed: tuple[Network, ...]
    trusted_proxies: tuple[Network, ...] = ()
    https_host: str | None = None

    @classmethod
    def load(cls, path: Path | None = None) -> NetworkPolicy:
        with open(path or DEFAULT_CONFIG, encoding="utf-8") as source:
            config = yaml.safe_load(source)
        mode = os.environ.get("CORIOPS_NETWORK_MODE", "local")
        if mode == "https-rehearsal":
            if config["retention"]["live_data_enabled"] is not False:
                raise ValueError("HTTPS 리허설은 합성 자료 전용입니다.")
            if config["authentication"]["cookies"]["secure"] is not True:
                raise ValueError("HTTPS 리허설은 Secure 쿠키가 필요합니다.")
            raw = config["https_rehearsal"]
            host = raw["host"]
            if not isinstance(host, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.test", host):
                raise ValueError("리허설 전용 .test 호스트가 필요합니다.")
            proxies = _rehearsal_networks(raw["trusted_proxy_cidrs"])
            clients = _rehearsal_networks(raw["allowed_client_cidrs"])
            # 리허설에서는 문서용 두 망만 사용한다. 프록시 한 대와 업무 PC, 게이트웨이를 분리한다.
            if (proxies != (ip_network("198.51.100.2/32"),)
                    or any(not net.subnet_of(ip_network("192.0.2.16/28")) for net in clients)):
                raise ValueError("리허설 프록시 단일 주소와 별도의 업무 PC 대역이 필요합니다.")
            return cls(clients, proxies, host)
        if mode != "local":
            raise ValueError("알 수 없는 CORIOPS_NETWORK_MODE입니다.")
        raw = config["network"]
        return cls(tuple(ip_network(value) for value in raw["allowed_client_cidrs"]),
                   tuple(ip_network(value) for value in raw["trusted_proxy_cidrs"]))

    def evaluate(self, peer: str, headers: Headers, method: str) -> tuple[str, bool]:
        """기록할 주소와 허용 여부. 불명확한 전달 헤더는 원문 대신 TCP 상대 주소만 기록한다."""
        if self.https_host is None:
            address = self.client_ip(peer, headers.get("x-forwarded-for"))
            return address, self.allows(address)

        forwarded = headers.getlist("x-forwarded-for")
        if not _contains(self.trusted_proxies, peer) or len(forwarded) != 1 or "%" in forwarded[0]:
            return peer, False
        try:
            address = str(ip_address(forwarded[0]))
        except ValueError:  # 빈 값, 여러 홉, 주소 외 문자열
            return peer, False
        origins = headers.getlist("origin")
        valid = (self.allows(address) and not _contains(self.trusted_proxies, address)
                 and headers.getlist("host") == [self.https_host]
                 and headers.getlist("x-forwarded-host") == [self.https_host]
                 and headers.getlist("x-forwarded-proto") == ["https"]
                 and "forwarded" not in headers and "x-real-ip" not in headers
                 and (origins == [f"https://{self.https_host}"] or (not origins and method in {"GET", "HEAD"})))
        return address, valid

    def client_ip(self, peer: str, forwarded_for: str | None) -> str:
        """신뢰하는 프록시(Caddy 등)를 거친 경우에만 X-Forwarded-For를 오른쪽부터 읽는다."""
        if not forwarded_for or not _contains(self.trusted_proxies, peer):
            return peer
        for hop in reversed([part.strip() for part in forwarded_for.split(",")]):
            if not _contains(self.trusted_proxies, hop):
                return hop
        return peer

    def allows(self, address: str) -> bool:
        # 해석할 수 없는 주소는 허용하지 않는다(실패 시 닫힘).
        return _contains(self.allowed, address)


def _rehearsal_networks(values: object) -> tuple[IPv4Network, ...]:
    if not isinstance(values, list) or not values or not all(isinstance(v, str) and "/" in v for v in values):
        raise ValueError("비어 있지 않은 IPv4 CIDR 목록이 필요합니다.")
    return tuple(IPv4Network(value) for value in values)
