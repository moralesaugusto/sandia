"""Custom DNS rules in the AdGuard filter syntax, restricted to what Unbound
can enforce. A line that uses anything else is rejected with a reason,
never silently ignored.

    ||example.org^                       block example.org and its subdomains
    @@||example.org^                     allow it (wins over a block of the same name)
    ||example.org^$dnsrewrite=192.0.2.1  answer with an address (or a host name: CNAME)
    192.0.2.1 host.example.org           hosts-style: answer for exactly that name
    0.0.0.0 ads.example.org              hosts-style block
    ! comment / # comment
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass

from .model import BLOCK_MODES

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_DOMAIN_RE = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$")
_BLOCKING_ADDRESSES = {"0.0.0.0", "127.0.0.1", "::", "::1"}
REWRITE_TTL = 300


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    kind: str  # "block" | "allow" | "rewrite" | "host"
    domain: str
    target: str = ""  # rewrite answer, or the hosts-style address


def domain_name(text: str) -> str:
    domain = text.strip().lower().rstrip(".")
    if not domain or len(domain) > 253 or not _DOMAIN_RE.match(domain):
        raise RuleError(
            f"{text!r} is not a plain domain name (wildcards, regular expressions and paths are not supported)"
        )
    return domain


def is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def parse_rule(line: str) -> Rule | None:
    """The rule on this line, None for a blank line or comment. Raises
    RuleError for syntax Unbound cannot enforce."""
    line = line.strip()
    if not line or line[0] in "!#":
        return None
    allow = line.startswith("@@")
    body = line[2:] if allow else line
    if body.startswith("||"):
        pattern, _, modifiers = body[2:].partition("$")
        domain = domain_name(pattern.removesuffix("^"))
        if not modifiers:
            return Rule("allow" if allow else "block", domain)
        name, _, value = modifiers.partition("=")
        if allow or name != "dnsrewrite" or not value:
            raise RuleError(f"unsupported modifier ${modifiers}")
        if is_ip(value):
            return Rule("rewrite", domain, value)
        return Rule("rewrite", domain, domain_name(value))
    parts = body.split()
    if not allow and len(parts) == 2 and is_ip(parts[0]):
        return Rule("host", domain_name(parts[1]), str(ipaddress.ip_address(parts[0])))
    raise RuleError(
        "unsupported rule syntax; use ||domain^, @@||domain^, ||domain^$dnsrewrite=<address> or a hosts-style line"
    )


def _record(domain: str, value: str) -> str:
    if is_ip(value):
        rtype = "AAAA" if ":" in value else "A"
        return f'local-data: "{domain}. {REWRITE_TTL} IN {rtype} {value}"'
    return f'local-data: "{domain}. {REWRITE_TTL} IN CNAME {value}."'


_PRIORITY = {"block": 1, "rewrite": 2, "allow": 3}


def _zone_rules(rules: list[Rule]) -> dict[str, tuple[str, list[str]]]:
    """domain -> (winning kind, rewrite answers): allow beats rewrite beats
    block, so one rule per name reaches Unbound."""
    zones: dict[str, tuple[str, list[str]]] = {}
    for rule in rules:
        kind = (
            "block"
            if rule.kind == "host" and rule.target in _BLOCKING_ADDRESSES
            else rule.kind
        )
        if kind == "host":
            continue
        current = zones.get(rule.domain)
        if current is None or _PRIORITY[kind] > _PRIORITY[current[0]]:
            zones[rule.domain] = (kind, [rule.target] if kind == "rewrite" else [])
        elif kind == "rewrite" == current[0]:
            current[1].append(rule.target)
    return zones


def unbound_lines(lines: list[str], block_mode: str) -> list[str]:
    """The local-zone/local-data lines enforcing these rules. Lines that do
    not parse are skipped here (validate_config reports them)."""
    rules = []
    for line in lines:
        try:
            rule = parse_rule(line)
        except RuleError:
            continue
        if rule:
            rules.append(rule)
    zone_type = BLOCK_MODES[block_mode]
    out = []
    for domain, (kind, answers) in _zone_rules(rules).items():
        if kind == "block":
            out.append(f'local-zone: "{domain}." {zone_type}')
        elif kind == "allow":
            out.append(f'local-zone: "{domain}." transparent')
        else:
            out.append(f'local-zone: "{domain}." redirect')
            out.extend(_record(domain, answer) for answer in answers)
    for rule in rules:
        if rule.kind == "host" and rule.target not in _BLOCKING_ADDRESSES:
            out.append(_record(rule.domain, rule.target))
    return out


@dataclass(frozen=True)
class Verdict:
    action: str  # "blocked" | "allowed" | "rewritten" | "answered" | "none"
    rule: str = ""  # the rule line that decided it


def evaluate(domain: str, lines: list[str]) -> Verdict:
    """What the saved rules do to this name, by Unbound's own matching: the
    most specific local-zone wins, and an exact hosts-style line answers
    that name only."""
    domain = domain.strip().lower().rstrip(".")
    parsed = []
    for line in lines:
        try:
            rule = parse_rule(line)
        except RuleError:
            continue
        if rule:
            parsed.append((rule, line.strip()))
    zones = _zone_rules([rule for rule, _ in parsed])
    labels = domain.split(".")
    for i in range(len(labels)):
        suffix = ".".join(labels[i:])
        if suffix in zones:
            kind = zones[suffix][0]
            source = next(
                text
                for rule, text in parsed
                if rule.domain == suffix and _zone_kind(rule) == kind
            )
            return Verdict(
                {"block": "blocked", "allow": "allowed", "rewrite": "rewritten"}[kind],
                source,
            )
    for rule, text in parsed:
        if rule.kind == "host" and rule.domain == domain:
            return Verdict("answered", text)
    return Verdict("none")


def _zone_kind(rule: Rule) -> str:
    return (
        "block"
        if rule.kind == "host" and rule.target in _BLOCKING_ADDRESSES
        else rule.kind
    )
