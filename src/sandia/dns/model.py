"""What Sandia manages in Unbound, as plain data. The managed drop-in file
(config_file.py) is the only place it is stored."""

from __future__ import annotations

from dataclasses import dataclass, field

ZONE_SUFFIX = ".rpz.sandia"

# Offered on a fresh install, switched off and not downloaded until enabled:
# slug -> (title, url).
DEFAULT_LISTS = {
    "adguard-dns-filter": ("AdGuard DNS filter", "https://adguardteam.github.io/HostlistsRegistry/assets/filter_1.txt"),
    "adaway-default-blocklist": ("AdAway default blocklist", "https://adguardteam.github.io/HostlistsRegistry/assets/filter_2.txt"),
}
LIST_FILE_PREFIX = "sandia-list-"
DOT_PORT = 853
DOH_PORT = 443

# How a blocked name is answered; each maps to an Unbound local-zone type.
BLOCK_MODES = {
    "nxdomain": "always_nxdomain",
    "refuse": "always_refuse",
    "null": "always_null",
}
RECORD_TYPES = ("A", "AAAA", "CNAME")
ACCESS_ACTIONS = ("allow", "deny", "refuse", "allow_snoop", "allow_setrd")


@dataclass
class Upstream:
    address: str  # IP address, optionally with @port
    tls_name: str = ""  # certificate name for DNS-over-TLS upstreams


@dataclass
class Record:
    """A local answer. A name starting with `*.` is a wildcard rewrite: it
    answers for the domain and every name below it (Unbound's `redirect`
    zone), so it has no reverse record."""

    name: str
    type: str  # one of RECORD_TYPES
    value: str
    ttl: int = 300
    ptr: bool = False  # also answer the reverse lookup (A/AAAA only)


@dataclass
class Blocklist:
    """An RPZ zone Unbound downloads and refreshes itself. `name` is the
    zone's own domain (its SOA owner, e.g. rpz.example.org): Unbound loads
    nothing if it differs from the zone the URL serves."""

    name: str
    url: str
    # A list Sandia converts itself (AdGuard or hosts format) and writes as a
    # zone file Unbound loads from disk: `name` is then slug + ZONE_SUFFIX and
    # the source URL lives in Sandia's list state (dns/lists.py), not here.
    managed: bool = False
    # A disabled list stays in Sandia's records but is not given to Unbound.
    enabled: bool = True

    @property
    def slug(self) -> str:
        return self.name.removesuffix(ZONE_SUFFIX)


@dataclass
class DnsConfig:
    # Every interface and every client by default; narrow them on the DNS settings page.
    listen: list[str] = field(default_factory=lambda: ["0.0.0.0", "::"])
    access: list[tuple[str, str]] = field(
        default_factory=lambda: [("0.0.0.0/0", "allow"), ("::/0", "allow")]
    )
    upstreams: list[Upstream] = field(
        default_factory=list
    )  # empty: resolve from the root servers
    prefetch: bool = True
    qname_minimisation: bool = True
    hide_identity: bool = True
    hide_version: bool = True
    cache_min_ttl: int = 0
    cache_max_ttl: int = 86400
    msg_cache_size: str = "4m"
    rrset_cache_size: str = "8m"
    dot: bool = False
    doh: bool = False
    tls_cert: str = ""
    tls_key: str = ""
    log_queries: bool = True
    block_mode: str = "nxdomain"
    rules: list[str] = field(default_factory=list)  # AdGuard-syntax lines, see rules.py
    # Blocked services (dns/services.py): service id -> the domains blocked
    # for it, copied from the catalogue when it was switched on.
    services: dict[str, list[str]] = field(default_factory=dict)
    # Services in detect mode: answered as usual, each query marked in the
    # query log (an `inform` local zone). Same shape as services.
    detect: dict[str, list[str]] = field(default_factory=dict)
    # Client addresses or networks no filtering applies to: custom rules,
    # blocked services and blocklists skip them (Unbound tags, config_file.py).
    exclude: list[str] = field(default_factory=list)
    records: list[Record] = field(default_factory=list)
    blocklists: list[Blocklist] = field(
        default_factory=lambda: [Blocklist(slug + ZONE_SUFFIX, "", managed=True, enabled=False) for slug in DEFAULT_LISTS]
    )
    # Extra `server:` options from options.py, as key -> values; only those
    # that differ from Unbound's default are present.
    options: dict[str, list[str]] = field(default_factory=dict)
    # Lines and clauses Sandia does not manage, kept as they were.
    extra_server: list[str] = field(default_factory=list)
    extra_clauses: str = ""

    @property
    def enforced_rules(self) -> list[str]:
        """Custom rules plus the blocked services' domains. An allow rule
        beats a block of the same name (rules.py), so a custom @@ rule
        can let one name of a blocked service through."""
        return self.rules + [f"||{d}^" for domains in self.services.values() for d in domains]
