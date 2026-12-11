import asyncio
import socket
import struct

import pytest

from sandia.dns import upstreams
from sandia.dns.model import Upstream


def test_plain_field_is_addresses_only():
    assert upstreams.parse_plain("1.1.1.1\n9.9.9.9, 8.8.8.8@5353") == [
        Upstream("1.1.1.1"),
        Upstream("9.9.9.9"),
        Upstream("8.8.8.8@5353"),
    ]


async def test_encrypted_field_takes_address_name_tls_and_https_forms(monkeypatch):
    async def fake_lookup(host):
        return {"cloudflare-dns.com": ["1.1.1.1", "1.0.0.1"], "dns.quad9.net": ["9.9.9.9"]}[host]

    monkeypatch.setattr(upstreams, "_addresses", fake_lookup)
    found = await upstreams.parse_encrypted(
        "8.8.8.8 dns.google\nhttps://cloudflare-dns.com/dns-query\ntls://dns.quad9.net"
    )
    assert found == [
        Upstream("8.8.8.8", "dns.google"),
        Upstream("1.1.1.1", "cloudflare-dns.com"),
        Upstream("1.0.0.1", "cloudflare-dns.com"),
        Upstream("9.9.9.9", "dns.quad9.net"),
    ]


@pytest.mark.parametrize(
    "line",
    ["1.1.1.1", "https://cloudflare-dns.com:8443/dns-query", "http://x.example/", "cloudflare-dns.com extra", "https://user@x.example/"],
)
async def test_encrypted_field_refuses_what_it_cannot_use(line):
    with pytest.raises(ValueError):
        await upstreams.parse_encrypted(line)


class _Responder(asyncio.DatagramProtocol):
    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        question = data[12:]
        reply = data[:2] + b"\x81\x80" + struct.pack(">HHHH", 1, 1, 0, 0) + question
        reply += b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton("93.184.216.34")
        self.transport.sendto(reply, addr)


async def test_check_reports_an_answering_and_a_silent_server():
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(_Responder, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    silent.bind(("127.0.0.1", 0))  # bound but never answers
    quiet_port = silent.getsockname()[1]
    upstreams.TIMEOUT = 0.5
    try:
        good, bad = await upstreams.check_upstreams([Upstream(f"127.0.0.1@{port}"), Upstream(f"127.0.0.1@{quiet_port}")])
    finally:
        transport.close()
        silent.close()
    assert good.ok and "NOERROR, 1 answers" in good.detail
    assert not bad.ok and "no answer" in bad.detail


async def test_check_of_a_tls_server_that_is_not_there_says_so():
    probe_socket = socket.socket()
    probe_socket.bind(("127.0.0.1", 0))
    port = probe_socket.getsockname()[1]
    probe_socket.close()  # nothing listens here now
    (result,) = await upstreams.check_upstreams([Upstream(f"127.0.0.1@{port}", "dns.example")])
    assert not result.ok and result.encrypted and "cannot connect" in result.detail


async def test_known_providers_use_their_dns_over_tls_addresses():
    found = await upstreams.parse_encrypted("https://cloudflare-dns.com/dns-query")
    assert [u.address for u in found] == ["1.1.1.1", "1.0.0.1"] and {u.tls_name for u in found} == {"cloudflare-dns.com"}


async def test_saving_keeps_only_addresses_that_answer_and_refuses_if_none_do(monkeypatch):
    async def fake_check(u):
        return upstreams.CheckResult(u.address, True, u.address == "1.0.0.1", "down" if u.address != "1.0.0.1" else "ok")

    monkeypatch.setattr(upstreams, "_check_tls", fake_check)
    assert [u.address for u in await upstreams.parse_encrypted("tls://cloudflare-dns.com", reachable_only=True)] == ["1.0.0.1"]
    # typed as address + name: kept as written, never filtered
    assert [u.address for u in await upstreams.parse_encrypted("5.5.5.5 x.example", reachable_only=True)] == ["5.5.5.5"]
    monkeypatch.setattr(upstreams, "WELL_KNOWN", {"dns.google": ["8.8.8.8"]})
    with pytest.raises(ValueError, match="none of the addresses of dns.google"):
        await upstreams.parse_encrypted("tls://dns.google", reachable_only=True)
