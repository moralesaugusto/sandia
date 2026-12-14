"""What a pending DNS config change does, in plain terms: the differences
between the live and the proposed managed file as parsed, not a prediction
of query behavior."""

from __future__ import annotations

from dataclasses import dataclass, field

from .config_file import needs_restart, parse_dns_config
from .model import DnsConfig

_LABELS = {
    "listen": "Listen addresses",
    "access": "Allowed clients",
    "upstreams": "Upstream resolvers",
    "prefetch": "Prefetch",
    "qname_minimisation": "QNAME minimisation",
    "hide_identity": "Hide identity",
    "hide_version": "Hide version",
    "cache_min_ttl": "Minimum cache TTL",
    "cache_max_ttl": "Maximum cache TTL",
    "msg_cache_size": "Message cache size",
    "rrset_cache_size": "RRset cache size",
    "dot": "DNS-over-TLS",
    "doh": "DNS-over-HTTPS",
    "tls_cert": "Certificate",
    "tls_key": "Private key",
    "log_queries": "Query logging",
    "block_mode": "Block mode",
}
_LISTS = {"rules": "rule", "services": "blocked service", "detect": "detected service", "exclude": "client excluded from filtering", "records": "record", "blocklists": "blocklist"}


@dataclass
class DnsImpact:
    changes: list[tuple[str, str, str]] = field(
        default_factory=list
    )  # (setting, before, after)
    added: dict[str, list[str]] = field(default_factory=dict)
    removed: dict[str, list[str]] = field(default_factory=dict)
    restart: bool = False
    file_changes: bool = False  # the file differs although no setting does
    exposes_resolver: bool = False  # listening beyond loopback with a broad allow rule

    @property
    def unchanged(self) -> bool:
        return not (self.changes or self.added or self.removed)


def _show(value) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, list):
        return ", ".join(_item(v) for v in value) or "-"
    return str(value) if value != "" else "-"


def _item(value) -> str:
    if isinstance(value, tuple):
        return " ".join(value)
    if hasattr(value, "tls_name"):
        return value.address + (f" ({value.tls_name})" if value.tls_name else "")
    return str(value)


def _opens_to_everyone(config: DnsConfig) -> bool:
    return any(
        subnet in ("0.0.0.0/0", "::/0") and action.startswith("allow")
        for subnet, action in config.access
    )


def assess_dns(old_text: str, new_text: str, can_reload: bool = True) -> DnsImpact:
    """`can_reload` is whether Unbound's control socket is there to reload
    through; without it every change restarts the service. Raises ParseError
    when either file cannot be read."""
    old = (
        parse_dns_config(old_text)
        if old_text.strip()
        else DnsConfig(listen=[], access=[])
    )
    new = parse_dns_config(new_text)
    impact = DnsImpact()
    for name, label in _LABELS.items():
        before, after = getattr(old, name), getattr(new, name)
        if before != after:
            impact.changes.append((label, _show(before), _show(after)))
    for name, noun in _LISTS.items():
        before = [repr_item(i) for i in getattr(old, name)]
        after = [repr_item(i) for i in getattr(new, name)]
        if added := [i for i in after if i not in before]:
            impact.added[noun] = added
        if removed := [i for i in before if i not in after]:
            impact.removed[noun] = removed
    if old.extra_server != new.extra_server or old.extra_clauses != new.extra_clauses:
        impact.changes.append(
            ("Other Unbound settings", "changed by hand", "changed by hand")
        )
    impact.file_changes = old_text != new_text
    impact.restart = not can_reload or needs_restart(old_text, new_text)
    impact.exposes_resolver = _opens_to_everyone(new) and not _opens_to_everyone(old)
    return impact


def repr_item(item) -> str:
    if hasattr(item, "url"):
        return f"{item.name}: {item.url}"
    if hasattr(item, "ttl"):
        return f"{item.name} {item.type} {item.value}"
    return str(item)
