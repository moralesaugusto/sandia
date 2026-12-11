"""Reading AdGuard-style filter lists and hosts files, and turning them into
an RPZ zone Unbound can load.

Supported lines (anything else is counted as skipped, never guessed at):
  ||example.org^            block the domain and its subdomains
  @@||example.org^          exception: the domain and its subdomains
  0.0.0.0 example.org       hosts line: block that exact name (several names allowed)
  example.org               a bare domain: block that exact name
A `$important` modifier is accepted; lines with any other modifier ($dnstype,
$client, $dnsrewrite, ...) mean something Unbound's RPZ cannot express, so
they are skipped. Comments start with `!` or `#`."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .rules import is_ip

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_DOMAIN = re.compile(rf"^{_LABEL}(?:\.{_LABEL})+$")
# Names every hosts file lists for the machine itself; blocking them would break it.
_LOCAL_NAMES = {"localhost", "localhost.localdomain", "local", "broadcasthost", "ip6-localhost", "ip6-loopback"}
_SUBTREE = re.compile(r"^(@@)?\|\|([^/\^|$*]+)\^(?:\$(.*))?$")


@dataclass
class ParsedList:
    block_subtree: set[str] = field(default_factory=set)
    block_exact: set[str] = field(default_factory=set)
    allow_subtree: set[str] = field(default_factory=set)
    skipped: int = 0


def _domain(value: str) -> str | None:
    value = value.lower().rstrip(".")
    return value if len(value) <= 253 and _DOMAIN.match(value) else None


def parse_list(text: str) -> ParsedList:
    parsed = ParsedList()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "!#" or line.startswith("[Adblock"):
            continue
        match = _SUBTREE.match(line)
        if match:
            exception, name, modifiers = match.groups()
            domain = _domain(name)
            if domain and (modifiers is None or modifiers == "important"):
                (parsed.allow_subtree if exception else parsed.block_subtree).add(domain)
            else:
                parsed.skipped += 1
            continue
        tokens = line.split("#", 1)[0].split()
        if len(tokens) >= 2 and is_ip(tokens[0]):
            names = [_domain(t) for t in tokens[1:]]
            parsed.block_exact.update(n for n in names if n and n not in _LOCAL_NAMES)
            continue  # "127.0.0.1 localhost" and the like are not blocks, not errors
        if len(tokens) == 1 and (domain := _domain(tokens[0])):
            parsed.block_exact.add(domain)
        else:
            parsed.skipped += 1
    return parsed


def _parents(domain: str):
    labels = domain.split(".")
    for i in range(1, len(labels) - 1):
        yield ".".join(labels[i:])


@dataclass
class Zone:
    text: str
    rules: int  # blocked names written
    exceptions: int  # passthrough names written
    skipped: int


def build_zone(apex: str, parsed: ParsedList, serial: int) -> Zone:
    """An RPZ zone: `name CNAME .` answers NXDOMAIN, `name CNAME rpz-passthru.`
    lets a name through. Owner names are relative to the zone apex, which is
    how RPZ spells the name being matched. Names already covered by a blocked
    parent are left out."""
    subtree = parsed.block_subtree
    exact = {d for d in parsed.block_exact if d not in subtree}
    lines = [
        f"$ORIGIN {apex}.",
        "$TTL 300",
        f"@ IN SOA localhost. root.localhost. {serial} 3600 600 86400 300",
        "@ IN NS localhost.",
    ]
    rules = 0
    for domain in sorted(subtree):
        if any(p in subtree for p in _parents(domain)):
            continue
        lines += [f"{domain} CNAME .", f"*.{domain} CNAME ."]
        rules += 1
    for domain in sorted(exact):
        if any(p in subtree for p in _parents(domain)):
            continue
        lines.append(f"{domain} CNAME .")
        rules += 1
    exceptions = 0
    blocked_roots = subtree | exact
    above_blocked = {p for blocked in blocked_roots for p in _parents(blocked)}
    for domain in sorted(parsed.allow_subtree):
        # Only an exception that has something to override needs writing.
        if domain in blocked_roots or domain in above_blocked or any(p in subtree for p in _parents(domain)):
            lines += [f"{domain} CNAME rpz-passthru.", f"*.{domain} CNAME rpz-passthru."]
            exceptions += 1
    return Zone("\n".join(lines) + "\n", rules, exceptions, parsed.skipped)
