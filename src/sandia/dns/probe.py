"""A single DNS query sent to a server over UDP, to show what it really
answers (rcode, flags and addresses). Plain RFC 1035; only A and AAAA
answers are decoded."""

from __future__ import annotations

import asyncio
import ipaddress
import secrets
import struct
from dataclasses import dataclass, field

RCODE_NAMES = ["NOERROR", "FORMERR", "SERVFAIL", "NXDOMAIN", "NOTIMP", "REFUSED"]
QTYPES = {"A": 1, "AAAA": 28, "CNAME": 5, "MX": 15, "TXT": 16, "NS": 2, "PTR": 12}


@dataclass
class ProbeResult:
    rcode: str
    authenticated: bool  # the AD flag: the server validated the answer with DNSSEC
    answers: int
    addresses: list[str] = field(default_factory=list)
    milliseconds: float = 0.0


class ProbeError(Exception):
    pass


def _skip_name(data: bytes, i: int) -> int:
    while True:
        if i >= len(data):
            raise ProbeError("truncated answer")
        length = data[i]
        if length == 0:
            return i + 1
        if length & 0xC0 == 0xC0:
            return i + 2
        i += 1 + length


def build_query(name: str, qtype: str, query_id: int) -> bytes:
    labels = b"".join(
        bytes([len(label)]) + label.encode("idna")
        for label in name.rstrip(".").split(".")
        if label
    )
    return (
        struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
        + labels
        + b"\0"
        + struct.pack(">HH", QTYPES[qtype], 1)
    )


def parse_answer(data: bytes, query_id: int) -> ProbeResult:
    if len(data) < 12:
        raise ProbeError("answer too short")
    ident, flags, qd, an, _ns, _ar = struct.unpack(">HHHHHH", data[:12])
    if ident != query_id:
        raise ProbeError("answer does not match the query")
    i = 12
    for _ in range(qd):
        i = _skip_name(data, i) + 4
    result = ProbeResult(
        rcode=RCODE_NAMES[flags & 0xF]
        if flags & 0xF < len(RCODE_NAMES)
        else str(flags & 0xF),
        authenticated=bool(flags & 0x20),
        answers=an,
    )
    for _ in range(an):
        i = _skip_name(data, i)
        rtype, _cls, _ttl, rdlength = struct.unpack(">HHIH", data[i : i + 10])
        i += 10
        rdata = data[i : i + rdlength]
        i += rdlength
        if rtype in (1, 28):
            result.addresses.append(str(ipaddress.ip_address(rdata)))
    return result


async def probe(
    server: str, name: str, qtype: str = "A", port: int = 53, timeout: float = 5.0
) -> ProbeResult:
    if qtype not in QTYPES:
        raise ProbeError(f"unsupported query type {qtype}")
    query_id = secrets.randbelow(65536)
    loop = asyncio.get_running_loop()
    done: asyncio.Future[bytes] = loop.create_future()

    class Protocol(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            if not done.done():
                done.set_result(data)

        def error_received(self, exc):
            if not done.done():
                done.set_exception(exc)

    started = loop.time()
    try:
        transport, _ = await loop.create_datagram_endpoint(
            Protocol, remote_addr=(server, port)
        )
    except OSError as exc:
        raise ProbeError(str(exc)) from exc
    try:
        transport.sendto(build_query(name, qtype, query_id))
        data = await asyncio.wait_for(done, timeout)
    except (TimeoutError, OSError) as exc:
        raise ProbeError(
            f"no answer from {server}:{port}" + (f" ({exc})" if str(exc) else "")
        ) from exc
    finally:
        transport.close()
    result = parse_answer(data, query_id)
    result.milliseconds = (loop.time() - started) * 1000
    return result
