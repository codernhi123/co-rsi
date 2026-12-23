# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure anti-CVE egress policy guards, credential bindings, and response redaction."""

from __future__ import annotations

import base64
import ipaddress
import json
import urllib.parse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, overload

from corsi.substrate.telemetry.log_redaction import redact

_SUPPORTED_SCHEMES = frozenset({"http", "https"})

_IMDS_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
    }
)
_IMDS_IPS = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("100.100.100.100"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)

_LOOPBACK_HOSTS = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_BLOCKED_V4_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("0.0.0.0/8"),
)
_BLOCKED_V6_NETWORKS = (
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("::/128"),
)
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


class ErrSecretLeak(RuntimeError):
    """Raised when credential injection violates the 4-tuple exact binding contract."""


class ErrEgressBlocked(RuntimeError):
    """Raised when an egress destination is blocked by IMDS, private-network, or allowlist policy."""


def normalize_fqdn(host: str) -> str:
    """Normalize a host/FQDN to lowercase without trailing dots; reject empty, whitespace, '/', or '*'."""
    if not isinstance(host, str):
        raise ValueError(f"Host must be a string, got {type(host).__name__}")
    cleaned = host.strip().lower().rstrip(".")
    if not cleaned:
        raise ValueError("Host must not be empty")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Host must not contain whitespace: {host!r}")
    if "/" in cleaned or "*" in cleaned:
        raise ValueError(f"Host must not contain '/' or '*' wildcards: {host!r}")
    return cleaned


def _strip_ip_brackets(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IPv4/IPv6 literal (stripping brackets/zone IDs and unwrapping IPv4-mapped IPv6)."""
    candidate = _strip_ip_brackets(host).split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def is_blocked_ip(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_loopback: bool,
) -> bool:
    """Return True if parsed IP falls in IMDS, private, link-local, ULA, unspecified, or blocked loopback."""
    if ip in _IMDS_IPS:
        return True
    if ip.is_loopback:
        return not allow_loopback
    if ip.is_unspecified or ip.is_link_local or ip.is_multicast:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _BLOCKED_V4_NETWORKS)
    return any(ip in net for net in _BLOCKED_V6_NETWORKS)


def is_blocked_egress_host(host: str, *, allow_loopback: bool = False) -> bool:
    """Return True if host targets IMDS, RFC 1918, link-local, ULA, unspecified, or disallowed loopback."""
    try:
        cleaned = normalize_fqdn(_strip_ip_brackets(host))
    except ValueError:
        return True

    ip = parse_ip_literal(cleaned)
    if ip is not None:
        return is_blocked_ip(ip, allow_loopback=allow_loopback)

    if cleaned in _IMDS_HOSTS:
        return True
    if cleaned.endswith(".metadata.google.internal") or cleaned.endswith(".metadata.goog"):
        return True
    if cleaned in _LOOPBACK_HOSTS or cleaned.endswith(".localhost"):
        return not allow_loopback
    return False


def extract_raw_host_port(url: str) -> tuple[str, str, str, int]:
    """Parse target URL and return (scheme, raw_host, norm_host, port) without silent canonical bypass."""
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in _SUPPORTED_SCHEMES:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    if not parsed.netloc:
        raise ValueError(f"Missing authority in URL: {url!r}")
    if "@" in parsed.netloc:
        raise ValueError("Userinfo in URL authority is forbidden")

    netloc = parsed.netloc
    if netloc.startswith("["):
        end_bracket = netloc.find("]")
        if end_bracket == -1:
            raise ValueError(f"Malformed IPv6 authority: {netloc!r}")
        raw_host = netloc[1:end_bracket]
        suffix_start = end_bracket + 1
        remainder = netloc[suffix_start:]
        if remainder.startswith(":"):
            port = int(remainder[1:])
        elif remainder == "":
            port = 443 if scheme == "https" else 80
        else:
            raise ValueError(f"Malformed IPv6 authority suffix: {netloc!r}")
    elif ":" in netloc:
        raw_host, port_str = netloc.rsplit(":", 1)
        port = int(port_str)
    else:
        raw_host = netloc
        port = 443 if scheme == "https" else 80

    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid port: {port}")
    return scheme, raw_host, normalize_fqdn(raw_host), port


def verify_egress_destination(url: str, *, allow_loopback: bool = False) -> tuple[str, str, int]:
    """Validate URL authority and reject IMDS/private destinations, returning (scheme, norm_host, port)."""
    scheme, raw_host, norm_host, port = extract_raw_host_port(url)
    if is_blocked_egress_host(raw_host, allow_loopback=allow_loopback):
        raise ErrEgressBlocked("imds_or_private_network")
    return scheme, norm_host, port


@dataclass(frozen=True)
class SecretBinding:
    """Exact 4-tuple binding authorizing credential injection to a single upstream origin."""

    secret_id: str
    lower_fqdn: str
    scheme_port: tuple[str, int]
    inject_target: Literal["header", "query"]
    secret_value: str
    header_name: str = "Authorization"
    value_prefix: str = "Bearer "
    query_param: str = "api_key"

    def __post_init__(self) -> None:
        if not self.secret_id or not isinstance(self.secret_id, str):
            raise ValueError("secret_id must be a non-empty string")
        if "*" in self.lower_fqdn:
            raise ValueError(f"Wildcards are forbidden in SecretBinding.lower_fqdn: {self.lower_fqdn!r}")
        object.__setattr__(self, "lower_fqdn", normalize_fqdn(_strip_ip_brackets(self.lower_fqdn)))

        if len(self.scheme_port) != 2:
            raise ValueError("scheme_port must be a (scheme, port) tuple")
        scheme, port = self.scheme_port
        scheme_lower = scheme.lower()
        if scheme_lower not in _SUPPORTED_SCHEMES:
            raise ValueError(f"Unsupported scheme in scheme_port: {scheme!r}")
        if type(port) is not int or not (1 <= port <= 65535):
            raise ValueError(f"Invalid port in scheme_port: {port!r}")
        object.__setattr__(self, "scheme_port", (scheme_lower, port))

        if self.inject_target not in ("header", "query"):
            raise ValueError(f"inject_target must be 'header' or 'query', got {self.inject_target!r}")
        if not self.secret_value:
            raise ValueError("secret_value must be non-empty")

    def key(self) -> tuple[str, str, tuple[str, int], str]:
        """Return the canonical 4-tuple match key."""
        return (self.secret_id, self.lower_fqdn, self.scheme_port, self.inject_target)


def _secret_variants(secret: str) -> list[str]:
    variants = [secret]
    if len(secret) >= 8:
        raw_bytes = secret.encode("utf-8")
        encoded_forms = (
            urllib.parse.quote(secret, safe=""),
            urllib.parse.quote_plus(secret),
            base64.b64encode(raw_bytes).decode("ascii"),
            base64.urlsafe_b64encode(raw_bytes).decode("ascii"),
            base64.b64encode(raw_bytes).decode("ascii").rstrip("="),
            base64.urlsafe_b64encode(raw_bytes).decode("ascii").rstrip("="),
            json.dumps(secret, ensure_ascii=False)[1:-1],
            json.dumps(secret, ensure_ascii=True)[1:-1],
        )
        for form in encoded_forms:
            if len(form) >= 8 and form not in variants:
                variants.append(form)
    return variants


def redact_secrets(data: bytes | str, secrets: Sequence[str]) -> bytes | str:
    """Reverse-redact real secrets and their URL/base64 encodings (>= 8 chars) from responses."""
    expanded: list[str] = []
    seen: set[str] = set()
    for secret in secrets:
        if not secret:
            continue
        for variant in _secret_variants(secret):
            if variant not in seen:
                seen.add(variant)
                expanded.append(variant)
    if not expanded:
        return data
    if isinstance(data, str):
        redacted = redact(data, expanded)
        if not isinstance(redacted, str):
            raise TypeError("redact must return str")
        return redacted
    decoded = data.decode("utf-8", errors="surrogateescape")
    redacted = redact(decoded, expanded)
    if not isinstance(redacted, str):
        raise TypeError("redact must return str")
    return redacted.encode("utf-8", errors="surrogateescape")


@overload
def strip_cross_origin_headers(
    headers: Mapping[str, str],
    orig_origin: object,
    next_origin: object,
    *,
    extra_headers: Iterable[str] = (),
) -> dict[str, str]:
    ...


@overload
def strip_cross_origin_headers(
    headers: Sequence[tuple[str, str]],
    orig_origin: object,
    next_origin: object,
    *,
    extra_headers: Iterable[str] = (),
) -> list[tuple[str, str]]:
    ...


def strip_cross_origin_headers(
    headers: Mapping[str, str] | Sequence[tuple[str, str]],
    orig_origin: object,
    next_origin: object,
    *,
    extra_headers: Iterable[str] = (),
) -> dict[str, str] | list[tuple[str, str]]:
    """Strip Authorization/Cookie/Proxy-Authorization (and extra headers) on cross-origin redirects."""
    is_mapping = isinstance(headers, Mapping)
    items = list(headers.items()) if is_mapping else list(headers)
    if orig_origin == next_origin:
        return dict(items) if is_mapping else items
    strip_names = set(_SENSITIVE_REDIRECT_HEADERS)
    strip_names.update(name.lower() for name in extra_headers)
    filtered = [(key, value) for key, value in items if key.lower() not in strip_names]
    return dict(filtered) if is_mapping else filtered


def render_nftables_egress_rules(proxy_port: int, *, proxy_addr: str = "127.0.0.1") -> str:
    """Render an nftables default-drop egress policy blocking DNS, IMDS, and RFC 1918."""
    if type(proxy_port) is not int or not (1 <= proxy_port <= 65535):
        raise ValueError(f"proxy_port must be in 1..65535, got {proxy_port!r}")
    validated_addr = ipaddress.ip_address(proxy_addr)
    addr_str = str(validated_addr)
    ip_family = "ip6" if validated_addr.version == 6 else "ip"
    return "\n".join(
        [
            "table inet corsi_egress {",
            "    chain output {",
            "        type filter hook output priority 0; policy drop;",
            "        ct state established,related accept",
            "        udp dport 53 drop",
            "        tcp dport 53 drop",
            "        ip daddr 169.254.0.0/16 drop",
            "        ip daddr 100.100.100.100 drop",
            "        ip daddr 10.0.0.0/8 drop",
            "        ip daddr 172.16.0.0/12 drop",
            "        ip daddr 192.168.0.0/16 drop",
            "        ip6 daddr fe80::/10 drop",
            "        ip6 daddr fc00::/7 drop",
            "        ip6 daddr fd00:ec2::254 drop",
            f"        {ip_family} daddr {addr_str} tcp dport {proxy_port} accept",
            '        oifname "lo" ip daddr 127.0.0.1 accept',
            "    }",
            "}",
        ]
    )
