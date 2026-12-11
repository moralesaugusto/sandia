"""The Unbound `server:` options Sandia exposes beyond its core settings.
Each is written only when it differs from Unbound's own default (checked
with `unbound-checkconf -o` on Unbound 1.26), so an untouched page leaves
the file unchanged. Anything not listed here can still be set in the Raw
DNS config page and is kept as written."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass

from .rules import RuleError, domain_name


@dataclass(frozen=True)
class Option:
    key: str
    kind: str  # "bool", "int", "size", "networks", "domains"
    default: str
    label: str
    hint: str
    group: str
    low: int = 0
    high: int = 1_000_000


NETWORK = "Network"
CACHE = "Cache"
SECURITY = "Security and privacy"
PERFORMANCE = "Performance"
LOGGING = "Logging"
GROUPS = (NETWORK, CACHE, SECURITY, PERFORMANCE, LOGGING)

OPTIONS = (
    Option("do-ip4", "bool", "yes", "Answer and query over IPv4", "", NETWORK),
    Option("do-ip6", "bool", "yes", "Answer and query over IPv6", "", NETWORK),
    Option("do-udp", "bool", "yes", "Use UDP", "", NETWORK),
    Option("do-tcp", "bool", "yes", "Use TCP", "", NETWORK),
    Option("prefer-ip6", "bool", "no", "Prefer IPv6 to reach upstream servers", "", NETWORK),
    Option("tcp-upstream", "bool", "no", "Use TCP only to reach upstream servers", "", NETWORK),
    Option("edns-buffer-size", "int", "1232", "EDNS buffer size (bytes)", "Larger values risk fragmented UDP.", NETWORK, 512, 65535),
    Option("serve-expired", "bool", "no", "Serve expired cache entries", "Answers from stale cache while it refreshes, or when upstreams are down.", CACHE),
    Option("serve-expired-ttl", "int", "86400", "Longest an expired entry is served (s)", "", CACHE, 0, 31_536_000),
    Option("serve-expired-client-timeout", "int", "1800", "Wait for a fresh answer before serving expired (ms)", "", CACHE, 0, 60_000),
    Option("neg-cache-size", "size", "1m", "Negative cache size", "Remembers NXDOMAIN and NODATA answers.", CACHE),
    Option("harden-glue", "bool", "yes", "Harden glue", "Only trust glue that is within the zone.", SECURITY),
    Option("harden-dnssec-stripped", "bool", "yes", "Require DNSSEC data for signed zones", "", SECURITY),
    Option("harden-below-nxdomain", "bool", "yes", "Harden below NXDOMAIN", "", SECURITY),
    Option("harden-referral-path", "bool", "no", "Harden the referral path", "Experimental; sends extra queries.", SECURITY),
    Option("harden-algo-downgrade", "bool", "no", "Harden against DNSSEC algorithm downgrade", "", SECURITY),
    Option("use-caps-for-id", "bool", "no", "0x20 random case in queries", "Extra spoofing protection; some servers break.", SECURITY),
    Option("aggressive-nsec", "bool", "yes", "Aggressive NSEC caching", "", SECURITY),
    Option("val-clean-additional", "bool", "no", "Remove unsigned data from validated answers", "", SECURITY),
    Option("val-permissive-mode", "bool", "no", "DNSSEC permissive mode", "Validation failures are logged but the answers are still returned.", SECURITY),
    Option("deny-any", "bool", "no", "Refuse ANY queries", "", SECURITY),
    Option("do-not-query-localhost", "bool", "yes", "Never query 127.0.0.0/8", "Turn off when an upstream runs on this machine.", SECURITY),
    Option("rrset-roundrobin", "bool", "yes", "Rotate the order of answer records", "", SECURITY),
    Option("minimal-responses", "bool", "yes", "Minimal responses", "Leaves out authority and additional sections when not needed.", SECURITY),
    Option("ratelimit", "int", "0", "Rate limit per zone (queries/s, 0 = off)", "", SECURITY),
    Option("ip-ratelimit", "int", "0", "Rate limit per client (queries/s, 0 = off)", "", SECURITY),
    Option("unwanted-reply-threshold", "int", "0", "Unwanted replies before the cache is flushed (0 = off)", "A spoofing defence.", SECURITY),
    Option("private-address", "networks", "", "Private address ranges (one per line)", "Answers pointing into these ranges are removed (DNS rebinding protection), except for the private domains below.", SECURITY),
    Option("private-domain", "domains", "", "Private domains (one per line)", "Names allowed to resolve to private addresses.", SECURITY),
    Option("domain-insecure", "domains", "", "Domains without DNSSEC validation (one per line)", "For internal zones that are not signed.", SECURITY),
    Option("fast-server-permil", "int", "0", "Share of queries sent to the fastest upstreams (per mille)", "Set on the Upstream resolvers card.", PERFORMANCE, 0, 1000),
    Option("num-threads", "int", "1", "Threads", "Roughly one per CPU core on a busy resolver.", PERFORMANCE, 1, 64),
    Option("outgoing-range", "int", "4096", "Outgoing ports per thread", "", PERFORMANCE, 16, 100_000),
    Option("so-reuseport", "bool", "yes", "SO_REUSEPORT", "Spreads incoming queries across threads.", PERFORMANCE),
    Option("verbosity", "int", "1", "Verbosity (0-5)", "Higher levels flood the journal.", LOGGING, 0, 5),
)
BY_KEY = {option.key: option for option in OPTIONS}


def validate_option(option: Option, values: list[str]) -> None:
    """Raises ValueError unless `values` is a legal setting for the option."""
    if option.kind in ("networks", "domains"):
        for value in values:
            try:
                if option.kind == "networks":
                    ipaddress.ip_network(value, strict=False)
                elif domain_name(value) != value:
                    raise RuleError("use lowercase without a trailing dot")
            except (ValueError, RuleError) as exc:
                raise ValueError(f"{option.key}: {value!r}: {exc}") from exc
        return
    if len(values) != 1:
        raise ValueError(f"{option.key} takes one value")
    value = values[0]
    if option.kind == "bool" and value not in ("yes", "no"):
        raise ValueError(f"{option.key} must be yes or no")
    if option.kind == "int" and not (value.isdigit() and option.low <= int(value) <= option.high):
        raise ValueError(f"{option.key} must be a number from {option.low} to {option.high}")
    if option.kind == "size" and not (value[:-1] if value[-1:].lower() in "kmg" else value).isdigit():
        raise ValueError(f"{option.key} is a number with an optional k, m or g suffix")
