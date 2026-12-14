"""Reading and writing the Sandia-managed Unbound drop-in file.

Sandia owns this whole file (settings.unbound_conf_path), so unlike the Kea
config it is rendered from the model rather than patched. What it does not
manage - unknown `server:` keys and other clauses - is kept in
DnsConfig.extra_server / extra_clauses and written back unchanged. Rules,
records and blocklists keep their source line in a `# rule:` / `# record:` /
`# blocklist:` comment inside a generated block, which is what is read back.
"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import replace
from pathlib import Path

from ..config import UNBOUND_LOG_FILE
from ..dhcpd.parser import ParseError
from .model import (
    ACCESS_ACTIONS,
    BLOCK_MODES,
    DOH_PORT,
    DOT_PORT,
    LIST_FILE_PREFIX,
    RECORD_TYPES,
    ZONE_SUFFIX,
    Blocklist,
    DnsConfig,
    Record,
    Upstream,
)
from .options import BY_KEY, OPTIONS, validate_option
from .rules import RuleError, domain_name, is_ip, parse_rule, unbound_lines

HEADER = "# Managed by Sandia. Edit it in the web console; other files in unbound.conf.d are not touched."
BEGIN = "# sandia:begin"
END = "# sandia:end"
RPZ_DIR = "/var/lib/unbound"
# With excluded clients, every filtering zone and blocklist carries this tag
# and every client but the excluded ones gets it (access-control-tag). An
# excluded client has an access-control entry of its own without the tag;
# Unbound uses the most specific entry, so filtering skips it.
FILTER_TAG = "sandia-filter"
# Unbound's built-in access rules, made explicit so they can carry the tag.
LOOPBACK = ("127.0.0.0/8", "::1/128")
# Without a CA bundle Unbound cannot verify a DNS-over-TLS upstream and answers SERVFAIL.
CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"

_BOOLS = {
    "prefetch": "prefetch",
    "qname-minimisation": "qname_minimisation",
    "hide-identity": "hide_identity",
    "hide-version": "hide_version",
}
_INTS = {"cache-min-ttl": "cache_min_ttl", "cache-max-ttl": "cache_max_ttl"}
_STRS = {"msg-cache-size": "msg_cache_size", "rrset-cache-size": "rrset_cache_size"}
# Written whenever query logging is on; reading them back would only repeat log_queries.
_LOG_KEYS = {
    "use-syslog",
    "logfile",
    "log-replies",
    "log-tag-queryreply",
    "log-local-actions",
    "log-servfail",
    "extended-statistics",
}
_GENERATED_KEYS = {
    "tls-service-key",
    "tls-service-pem",
    "tls-port",
    "https-port",
    "http-endpoint",
    "module-config",
    "tls-cert-bundle",
}

_CLAUSE_RE = re.compile(r"^([a-z][a-z0-9-]*):\s*$")
_SERVICE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_KEY_RE = re.compile(r"^([a-z][a-z0-9-]*):\s*(.*?)\s*$")


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def _unquote(value: str) -> str:
    return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value


def _split_clauses(text: str) -> list[tuple[str, list[str]]]:
    """(clause name, its raw lines) for each top-level clause. Lines before the
    first clause (comments) are returned under the name ""."""
    clauses: list[tuple[str, list[str]]] = [("", [])]
    for line in text.splitlines():
        match = _CLAUSE_RE.match(line)
        if match and not line[0].isspace():
            clauses.append((match.group(1), []))
        else:
            clauses[-1][1].append(line)
    return clauses


def parse_dns_config(text: str) -> DnsConfig:
    config = DnsConfig(listen=[], access=[], blocklists=[], log_queries=False)
    extra_clauses: list[str] = []
    for name, lines in _split_clauses(text):
        if name == "server":
            _parse_server(config, lines)
        elif name == "forward-zone" and _is_root_forward(lines):
            _parse_forward(config, lines)
        elif name == "rpz" and _parse_rpz(config, lines):
            pass
        elif name:
            extra_clauses.append(f"{name}:\n" + "\n".join(lines).rstrip("\n"))
    config.extra_clauses = "\n\n".join(extra_clauses)
    return config


def _parse_server(config: DnsConfig, lines: list[str]) -> None:
    generated = False
    for raw in lines:
        line = raw.strip()
        if line == BEGIN:
            generated = True
        elif line == END:
            generated = False
        elif generated:
            _parse_generated_comment(config, line)
        elif not line or line == HEADER:
            continue
        elif line.startswith("#"):
            config.extra_server.append(line)
        else:
            _parse_server_line(config, line)


def _parse_generated_comment(config: DnsConfig, line: str) -> None:
    if line.startswith("# block-mode: "):
        config.block_mode = line[len("# block-mode: ") :]
    elif line.startswith("# rule: "):
        config.rules.append(line[len("# rule: ") :])
    elif line.startswith("# service: "):
        service, _sep, domain = line[len("# service: ") :].partition(" ")
        domains = config.services.setdefault(service, [])
        if domain:
            domains.append(domain)
    elif line.startswith("# exclude: "):
        config.exclude.append(line[len("# exclude: ") :])
    elif line.startswith("# detect: "):
        service, _sep, domain = line[len("# detect: ") :].partition(" ")
        domains = config.detect.setdefault(service, [])
        if domain:
            domains.append(domain)
    elif line.startswith("# blocklist-off: "):
        name, _sep, url = line[len("# blocklist-off: ") :].partition(" ")
        config.blocklists.append(Blocklist(name, "" if url == "-" else url, managed=url == "-", enabled=False))
    elif line.startswith("# record: "):
        parts = line[len("# record: ") :].split()
        try:
            name, rtype, value, ttl, ptr = parts
            config.records.append(Record(name, rtype, value, int(ttl), ptr == "ptr"))
        except ValueError as exc:
            raise ParseError(f"cannot read generated record line: {line}") from exc


def _parse_server_line(config: DnsConfig, line: str) -> None:
    match = _KEY_RE.match(line)
    if not match:
        raise ParseError(f"cannot read line in the Unbound server clause: {line}")
    key, value = match.groups()
    value = _unquote(value)
    if key == "interface":
        _, _, port = value.partition("@")
        if port == str(DOT_PORT):
            config.dot = True
        elif port == str(DOH_PORT):
            config.doh = True
        else:
            config.listen.append(value)
    elif key == "access-control":
        subnet, _, action = value.partition(" ")
        config.access.append((subnet, action.strip()))
    elif key in _BOOLS:
        setattr(config, _BOOLS[key], value == "yes")
    elif key in _INTS:
        try:
            setattr(config, _INTS[key], int(value))
        except ValueError as exc:
            raise ParseError(f"{key} must be a number, got {value!r}") from exc
    elif key in _STRS:
        setattr(config, _STRS[key], value)
    elif key == "tls-service-pem":
        config.tls_cert = value
    elif key == "tls-service-key":
        config.tls_key = value
    elif key == "log-queries":
        config.log_queries = value == "yes"
    elif key in _LOG_KEYS or key in _GENERATED_KEYS:
        pass
    elif key in BY_KEY:
        config.options.setdefault(key, []).append(value)
    else:
        config.extra_server.append(line)


def _is_root_forward(lines: list[str]) -> bool:
    return any(line.strip() in ('name: "."', "name: .") for line in lines)


def _parse_forward(config: DnsConfig, lines: list[str]) -> None:
    for line in lines:
        match = _KEY_RE.match(line.strip())
        if match and match.group(1) == "forward-addr":
            address, _, tls_name = _unquote(match.group(2)).partition("#")
            if tls_name:
                address = address.removesuffix(f"@{DOT_PORT}")
            config.upstreams.append(Upstream(address, tls_name))


def _parse_rpz(config: DnsConfig, lines: list[str]) -> bool:
    values = {
        m.group(1): _unquote(m.group(2))
        for line in lines
        if (m := _KEY_RE.match(line.strip()))
    }
    if "name" not in values:
        return False
    if "url" not in values:
        if Path(values.get("zonefile", "")).name.startswith(LIST_FILE_PREFIX):
            config.blocklists.append(Blocklist(values["name"], "", managed=True))
            return True
        return False
    config.blocklists.append(Blocklist(values["name"], values["url"]))
    return True


_SIZE_RE = re.compile(r"^\d+[kKmMgG]?$")
_PATH_RE = re.compile(r"^/[A-Za-z0-9_./-]+$")
_URL_RE = re.compile(r"^https?://[^\s\"']+$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def _address(value: str, what: str) -> None:
    host, _, port = value.partition("@")
    if not is_ip(host) or (port and not (port.isdigit() and 0 < int(port) < 65536)):
        raise ValueError(
            f"{what} {value!r} is not an IP address (optionally with @port)"
        )


def validate_config(config: DnsConfig) -> None:
    """Raises ValueError for a model that cannot be written. Every value ends
    up inside a quoted config line, so each is checked against a strict shape."""
    if config.block_mode not in BLOCK_MODES:
        raise ValueError(f"unknown block mode {config.block_mode!r}")
    if (config.dot or config.doh) and not (config.tls_cert and config.tls_key):
        raise ValueError("DNS-over-TLS and DNS-over-HTTPS need a certificate and key")
    for path in (config.tls_cert, config.tls_key):
        if path and not _PATH_RE.match(path):
            raise ValueError(f"{path!r} is not a plain absolute file path")
    if not config.listen:
        raise ValueError("at least one listen address is required")
    for address in config.listen:
        _address(address, "listen address")
    for subnet, action in config.access:
        try:
            ipaddress.ip_network(subnet, strict=False)
        except ValueError as exc:
            raise ValueError(
                f"{subnet!r} is not a network such as 192.168.1.0/24"
            ) from exc
        if action not in ACCESS_ACTIONS:
            raise ValueError(f"unknown access action {action!r}")
    for upstream in config.upstreams:
        _address(upstream.address, "upstream")
        if upstream.tls_name:
            try:
                domain_name(upstream.tls_name)
            except RuleError as exc:
                raise ValueError(f"upstream certificate name: {exc}") from exc
    if len({bool(u.tls_name) for u in config.upstreams}) > 1:
        raise ValueError(
            "upstreams must be all DNS-over-TLS (with a certificate name) or all plain"
        )
    if not (
        _SIZE_RE.match(config.msg_cache_size)
        and _SIZE_RE.match(config.rrset_cache_size)
    ):
        raise ValueError("cache sizes are a number with an optional k, m or g suffix")
    if config.cache_min_ttl < 0 or config.cache_max_ttl < config.cache_min_ttl:
        raise ValueError("cache TTLs must satisfy 0 <= minimum <= maximum")
    for key, values in config.options.items():
        if key not in BY_KEY:
            raise ValueError(f"unknown option {key!r}")
        validate_option(BY_KEY[key], values)
    for rule in config.rules:
        try:
            parse_rule(rule)
        except RuleError as exc:
            raise ValueError(f"{rule!r}: {exc}") from exc
    if set(config.services) & set(config.detect):
        raise ValueError(f"a service cannot be blocked and detected: {', '.join(sorted(set(config.services) & set(config.detect)))}")
    for entry in config.exclude:
        covering_action(config, entry)
    for service, domains in [*config.services.items(), *config.detect.items()]:
        if not _SERVICE_RE.match(service):
            raise ValueError(f"{service!r} is not a service id")
        for domain in domains:
            try:
                domain_name(domain)
            except RuleError as exc:
                raise ValueError(f"service {service}: {exc}") from exc
    wildcards = {r.name[2:] for r in config.records if r.name.startswith("*.")}
    rule_zones = {
        line.split('"')[1].rstrip(".")
        for line in unbound_lines(config.enforced_rules, config.block_mode)
        if line.startswith("local-zone:")
    }
    for record in config.records:
        if record.type not in RECORD_TYPES:
            raise ValueError(f"record type must be one of {', '.join(RECORD_TYPES)}")
        try:
            domain_name(record.name.removeprefix("*."))
            if record.type == "CNAME":
                domain_name(record.value)
        except RuleError as exc:
            raise ValueError(f"record {record.name}: {exc}") from exc
        if record.type != "CNAME" and not (
            is_ip(record.value) and (":" in record.value) == (record.type == "AAAA")
        ):
            raise ValueError(
                f"record {record.name}: {record.value!r} is not a valid {record.type} address"
            )
        if not 0 <= record.ttl <= 2**31 - 1:
            raise ValueError(f"record {record.name}: invalid TTL")
        if record.ptr and record.type == "CNAME":
            raise ValueError(f"record {record.name}: a CNAME has no reverse record")
        if record.ptr and record.name.startswith("*."):
            raise ValueError(f"record {record.name}: a wildcard has no reverse record")
        if record.name.startswith("*.") and record.name[2:] in rule_zones:
            raise ValueError(
                f"record {record.name}: a custom rule or blocked service already covers {record.name[2:]}; remove one of them"
            )
        for zone in wildcards:
            if record.name.endswith("." + zone) and not record.name.startswith("*."):
                raise ValueError(
                    f"record {record.name} lies under the wildcard *.{zone}; Unbound cannot answer a name below a rewritten domain separately"
                )
    for blocklist in config.blocklists:
        if blocklist.managed:
            if not _SLUG_RE.match(blocklist.slug) or blocklist.name != blocklist.slug + ZONE_SUFFIX:
                raise ValueError(f"blocklist {blocklist.name!r}: not a list Sandia manages")
            continue
        try:
            zone = domain_name(blocklist.name)
        except RuleError as exc:
            raise ValueError(f"blocklist zone name: {exc}") from exc
        if zone != blocklist.name or not _URL_RE.match(blocklist.url):
            raise ValueError(f"blocklist {blocklist.name!r}: needs a lowercase zone name and an http(s) URL")


def covering_action(config: DnsConfig, entry: str) -> str:
    """The access action of the most specific access rule that covers an
    excluded client - its own entry gets the same action. Raises ValueError
    for an entry that is not an address or network, or that may not use
    this resolver at all."""
    try:
        network = ipaddress.ip_network(entry, strict=False)
    except ValueError as exc:
        raise ValueError(f"{entry!r} is not an IP address or a network such as 192.168.1.0/24") from exc
    rules = [(ipaddress.ip_network(subnet, strict=False), action) for subnet, action in config.access]
    rules += [(ipaddress.ip_network(loop), "allow") for loop in LOOPBACK if loop not in {str(n) for n, _a in rules}]
    covering = [
        (subnet.prefixlen, action)
        for subnet, action in rules
        if subnet.version == network.version and network.subnet_of(subnet)
    ]
    if not covering or not max(covering)[1].startswith("allow"):
        raise ValueError(f"{entry} is not allowed to use this resolver, so there is nothing to exclude it from")
    return max(covering)[1]


def _exclusion_lines(config: DnsConfig) -> list[str]:
    excluded = {str(ipaddress.ip_network(e, strict=False)) for e in config.exclude}
    subnets = {str(ipaddress.ip_network(subnet, strict=False)) for subnet, _a in config.access}
    out = [f'define-tag: "{FILTER_TAG}"']
    for subnet, _action in config.access:
        if str(ipaddress.ip_network(subnet, strict=False)) not in excluded:
            out.append(f'access-control-tag: {subnet} "{FILTER_TAG}"')
    for loop in LOOPBACK:
        if loop not in subnets and loop not in excluded:
            out += [f"access-control: {loop} allow", f'access-control-tag: {loop} "{FILTER_TAG}"']
    for entry in sorted(excluded - subnets):
        out.append(f"access-control: {entry} {covering_action(config, entry)}")
    return out


def detect_zones(config: DnsConfig) -> list[str]:
    """The domains of the detected services that get an `inform` local zone:
    answered as usual, each query logged. A name that already has a local
    zone (a custom rule, a blocked service, a wildcard record) keeps it - a
    block wins over detection - since Unbound allows one zone per name."""
    taken = {
        line.split('"')[1].rstrip(".")
        for line in unbound_lines(config.enforced_rules, config.block_mode)
        if line.startswith("local-zone:")
    } | wildcards_of(config)
    return sorted({d for domains in config.detect.values() for d in domains} - taken)


def wildcards_of(config: DnsConfig) -> set[str]:
    return {r.name[2:] for r in config.records if r.name.startswith("*.")}


def render_dns_config(config: DnsConfig) -> str:
    validate_config(config)
    out = [HEADER, "server:"]
    add = out.append
    for address in config.listen:
        add(f"  interface: {address}")
        if "@" in address:
            continue
        if config.dot:
            add(f"  interface: {address}@{DOT_PORT}")
        if config.doh:
            add(f"  interface: {address}@{DOH_PORT}")
    for subnet, action in config.access:
        add(f"  access-control: {subnet} {action}")
    for key, attr in _BOOLS.items():
        add(f"  {key}: {_yes(getattr(config, attr))}")
    for key, attr in _INTS.items():
        add(f"  {key}: {getattr(config, attr)}")
    for key, attr in _STRS.items():
        add(f"  {key}: {getattr(config, attr)}")
    for option in OPTIONS:
        for value in config.options.get(option.key, []):
            add(f"  {option.key}: {value}")
    add("  extended-statistics: yes")
    if config.dot or config.doh:
        add(f'  tls-service-pem: "{config.tls_cert}"')
        add(f'  tls-service-key: "{config.tls_key}"')
    if config.dot:
        add(f"  tls-port: {DOT_PORT}")
    if config.doh:
        add(f"  https-port: {DOH_PORT}")
        add('  http-endpoint: "/dns-query"')
    add(f"  log-queries: {_yes(config.log_queries)}")
    if config.log_queries:
        add("  use-syslog: no")  # Unbound's own file: no journal rate limit, read in by querydb.py
        add(f'  logfile: "{UNBOUND_LOG_FILE}"')
        for key in (
            "log-replies",
            "log-tag-queryreply",
            "log-local-actions",
            "log-servfail",
        ):
            add(f"  {key}: yes")
    if any(u.tls_name for u in config.upstreams):
        add(f'  tls-cert-bundle: "{CA_BUNDLE}"')
    if any(b.enabled for b in config.blocklists):
        add('  module-config: "respip validator iterator"')
    add(f"  {BEGIN}")
    add(f"  # block-mode: {config.block_mode}")
    for rule in config.rules:
        add(f"  # rule: {rule}")
    for service, domains in sorted(config.services.items()):
        if not domains:
            add(f"  # service: {service}")
        for domain in domains:
            add(f"  # service: {service} {domain}")
    for entry in config.exclude:
        add(f"  # exclude: {entry}")
    if config.exclude:
        out.extend(f"  {line}" for line in _exclusion_lines(config))
    for service, domains in sorted(config.detect.items()):
        if not domains:
            add(f"  # detect: {service}")
        for domain in domains:
            add(f"  # detect: {service} {domain}")
    for line in unbound_lines(config.enforced_rules, config.block_mode):
        add(f"  {line}")
        if config.exclude and line.startswith("local-zone:"):
            add(f'  local-zone-tag: "{line.split(chr(34))[1]}" "{FILTER_TAG}"')
    for domain in detect_zones(config):
        add(f'  local-zone: "{domain}." inform')
    for zone in sorted(wildcards_of(config)):
        add(f'  local-zone: "{zone}." redirect')
    for record in config.records:
        add(
            f"  # record: {record.name} {record.type} {record.value} {record.ttl} {'ptr' if record.ptr else 'noptr'}"
        )
        value = record.value + "." if record.type == "CNAME" else record.value
        host = record.name.removeprefix("*.")
        add(f'  local-data: "{host}. {record.ttl} IN {record.type} {value}"')
        if record.ptr:
            add(f'  local-data-ptr: "{record.value} {record.name}"')
    for blocklist in config.blocklists:
        if not blocklist.enabled:
            add(f"  # blocklist-off: {blocklist.name} {blocklist.url or '-'}")
    add(f"  {END}")
    out.extend(f"  {line}" for line in config.extra_server)
    if config.upstreams:
        out.append("")
        add("forward-zone:")
        add('  name: "."')
        tls = any(u.tls_name for u in config.upstreams)
        add(f"  forward-tls-upstream: {_yes(tls)}")
        for u in config.upstreams:
            if not u.tls_name:
                addr = u.address
            elif "@" in u.address:
                addr = f"{u.address}#{u.tls_name}"
            else:
                addr = f"{u.address}@{DOT_PORT}#{u.tls_name}"
            add(f"  forward-addr: {addr}")
    for blocklist in (b for b in config.blocklists if b.enabled):
        out.append("")
        add("rpz:")
        add(f'  name: "{blocklist.name}"')
        if blocklist.managed:
            add(f'  zonefile: "{RPZ_DIR}/{LIST_FILE_PREFIX}{blocklist.slug}.rpz"')
        else:
            add(f'  url: "{blocklist.url}"')
            add(f'  zonefile: "{RPZ_DIR}/sandia-rpz-{blocklist.name}.zone"')
        add("  rpz-log: yes")
        if config.exclude:
            add(f'  tags: "{FILTER_TAG}"')
        add(f'  rpz-log-name: "{blocklist.slug}"')
    if config.extra_clauses:
        out.extend(["", config.extra_clauses])
    return "\n".join(out) + "\n"


def needs_restart(old_text: str, new_text: str) -> bool:
    """Whether loading new_text takes a restart instead of `reload_keep_cache`.
    Only what was checked to take effect on a reload is exempt: rules,
    blocked and detected services, excluded clients, records, the block mode and the upstream addresses. Anything else
    (listeners, TLS, cache sizes, modules, hand-written settings) restarts -
    for instance Unbound does not re-read its CA bundle on a reload."""
    if not old_text.strip():
        return True
    try:
        old, new = parse_dns_config(old_text), parse_dns_config(new_text)
    except ParseError:
        return True

    def restart_relevant(config: DnsConfig) -> DnsConfig:
        return replace(
            config,
            rules=[],
            services={},
            detect={},
            exclude=[],
            records=[],
            block_mode="nxdomain",
            upstreams=[Upstream("", u.tls_name and "tls") for u in config.upstreams[:1]],
        )

    return restart_relevant(old) != restart_relevant(new)
