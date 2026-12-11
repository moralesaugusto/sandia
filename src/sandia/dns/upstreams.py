"""Turning the two upstream fields of the Settings page into `Upstream`s,
and testing that each one answers.

Plain field: one IP address per line (optionally `@port`).
Encrypted field: `1.1.1.1 cloudflare-dns.com`, `tls://cloudflare-dns.com`
or `https://cloudflare-dns.com/dns-query`. Unbound forwards over DNS-over-TLS
only, never DNS-over-HTTPS, so a name or an https URL means DNS-over-TLS to
that host on port 853; its addresses are looked up here, now, because a
forward-host inside the root zone would depend on the resolver itself."""

from __future__ import annotations

import asyncio
import socket
import ssl
import struct
from dataclasses import dataclass
from urllib.parse import urlsplit

from .model import DOT_PORT, Upstream
from .probe import ProbeError, build_query, parse_answer, probe
from .rules import RuleError, domain_name, is_ip

# Providers whose host name does not itself serve DNS-over-TLS (cloudflare-dns.com
# resolves to web addresses that do not answer on port 853). Every address is
# still verified by a TLS handshake against the name before it is saved.
WELL_KNOWN = {
    "cloudflare-dns.com": ["1.1.1.1", "1.0.0.1"],
    "one.one.one.one": ["1.1.1.1", "1.0.0.1"],
    "dns.quad9.net": ["9.9.9.9", "149.112.112.112"],
    "dns.google": ["8.8.8.8", "8.8.4.4"],
}
CHECK_NAME = "example.com"
TIMEOUT = 5.0

# One-click encrypted DNS providers: key -> (name, "address tls-name" lines).
PROVIDERS = {
    "cloudflare": ("Cloudflare", ["1.1.1.1 cloudflare-dns.com", "1.0.0.1 cloudflare-dns.com"]),
    "quad9": ("Quad9", ["9.9.9.9 dns.quad9.net", "149.112.112.112 dns.quad9.net"]),
    "google": ("Google", ["8.8.8.8 dns.google", "8.8.4.4 dns.google"]),
}


def merge_providers(text: str, chosen: list[str]) -> str:
    """The typed encrypted upstreams plus the lines of each chosen provider,
    without repeating a line the user typed as well."""
    preset = {line for key in chosen if key in PROVIDERS for line in PROVIDERS[key][1]}
    kept = [line for line in split_lines(text) if " ".join(line.split()) not in preset]
    for key in PROVIDERS:
        if key in chosen:
            kept.extend(PROVIDERS[key][1])
    return "\n".join(kept)


def active_providers(servers) -> tuple[list[str], str]:
    """Which providers the saved upstreams contain in full, and the remaining
    encrypted lines to show in the text box."""
    have = {f"{u.address} {u.tls_name}" for u in servers if u.tls_name}
    on = [key for key, (_name, lines) in PROVIDERS.items() if all(line in have for line in lines)]
    shown = have - {line for key in on for line in PROVIDERS[key][1]}
    return on, "\n".join(f"{u.address} {u.tls_name}" for u in servers if u.tls_name and f"{u.address} {u.tls_name}" in shown)


def split_lines(text: str) -> list[str]:
    return [line.strip() for line in text.replace(",", "\n").splitlines() if line.strip()]


def parse_plain(text: str) -> list[Upstream]:
    return [Upstream(line) for line in split_lines(text)]


async def _addresses(host: str) -> list[str]:
    if host in WELL_KNOWN:
        return WELL_KNOWN[host]
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"cannot look up {host}: {exc}") from exc
    found = list(dict.fromkeys(info[4][0] for info in infos))
    return sorted(found, key=lambda address: ":" in address)  # IPv4 first


async def parse_encrypted(text: str, reachable_only: bool = False) -> list[Upstream]:
    """`reachable_only` keeps, for a host name, only the addresses that
    complete a DNS-over-TLS query now; addresses typed as `ip name` are
    always kept as written."""
    upstreams: list[Upstream] = []
    for line in split_lines(text):
        if "://" in line:
            parts = urlsplit(line)
            if parts.scheme not in ("https", "tls") or not parts.hostname or parts.port or parts.username:
                raise ValueError(f"{line!r}: use https://host/dns-query or tls://host, without a port")
            host = parts.hostname
        else:
            host, _sep, name = line.partition(" ")
            if is_ip(host.partition("@")[0]):
                if not name.strip():
                    raise ValueError(f"{line!r}: add the certificate name after the address")
                upstreams.append(Upstream(host, name.strip()))
                continue
            if name.strip():
                raise ValueError(f"{line!r}: not an address followed by a certificate name")
        try:
            name = domain_name(host)
        except RuleError as exc:
            raise ValueError(f"{line!r}: {exc}") from exc
        found = [Upstream(address, name) for address in await _addresses(name)]
        if reachable_only:
            results = await asyncio.gather(*(_check_tls(u) for u in found))
            usable = [u for u, r in zip(found, results, strict=True) if r.ok]
            if not usable:
                raise ValueError(
                    f"none of the addresses of {name} answered DNS-over-TLS on port {DOT_PORT} ({results[0].detail}). "
                    f"If the provider uses other addresses, enter them as: address {name}"
                )
            found = usable
        upstreams.extend(found)
    return upstreams


@dataclass
class CheckResult:
    server: str
    encrypted: bool
    ok: bool
    detail: str
    milliseconds: float = 0.0


def _split_port(address: str, default: int) -> tuple[str, int]:
    host, _sep, port = address.partition("@")
    return host, int(port) if port else default


async def _check_plain(upstream: Upstream) -> CheckResult:
    host, port = _split_port(upstream.address, 53)
    try:
        result = await probe(host, CHECK_NAME, port=port, timeout=TIMEOUT)
    except ProbeError as exc:
        return CheckResult(upstream.address, False, False, str(exc))
    ok = result.rcode == "NOERROR" and result.answers > 0
    detail = f"{CHECK_NAME}: {result.rcode}, {result.answers} answers"
    return CheckResult(upstream.address, False, ok, detail, result.milliseconds)


async def _check_tls(upstream: Upstream) -> CheckResult:
    host, port = _split_port(upstream.address, DOT_PORT)
    label = f"{host}@{port} ({upstream.tls_name})"
    loop = asyncio.get_running_loop()
    started = loop.time()
    query_id = 0x5A5A
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ssl.create_default_context(), server_hostname=upstream.tls_name),
            TIMEOUT,
        )
    except ssl.SSLCertVerificationError as exc:
        return CheckResult(label, True, False, f"certificate not accepted for {upstream.tls_name}: {exc.verify_message}")
    except (TimeoutError, OSError, ssl.SSLError) as exc:
        return CheckResult(label, True, False, f"cannot connect: {str(exc) or 'timed out'}")
    try:
        query = build_query(CHECK_NAME, "A", query_id)
        writer.write(struct.pack(">H", len(query)) + query)
        await writer.drain()
        (length,) = struct.unpack(">H", await asyncio.wait_for(reader.readexactly(2), TIMEOUT))
        result = parse_answer(await asyncio.wait_for(reader.readexactly(length), TIMEOUT), query_id)
    except (TimeoutError, OSError, asyncio.IncompleteReadError, ProbeError) as exc:
        return CheckResult(label, True, False, f"connected, but no valid answer: {str(exc) or 'timed out'}")
    finally:
        writer.close()
    ok = result.rcode == "NOERROR" and result.answers > 0
    detail = f"{CHECK_NAME}: {result.rcode}, {result.answers} answers, certificate verified"
    return CheckResult(label, True, ok, detail, (loop.time() - started) * 1000)


async def check_upstreams(upstreams: list[Upstream]) -> list[CheckResult]:
    return list(await asyncio.gather(*(_check_tls(u) if u.tls_name else _check_plain(u) for u in upstreams)))
