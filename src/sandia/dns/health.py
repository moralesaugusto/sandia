"""A health check for Unbound built only from evidence Sandia can read:
the service state, unbound-checkconf, the control socket and its counters,
the managed config, and the certificate. Each finding says what was
observed; nothing is inferred beyond that."""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from ..config import Settings
from ..dhcpd.apply import CommandResult, check_live_config, service_status
from ..i18n import _
from .certs import read_cert
from .config_file import parse_dns_config
from .ctrl import UnboundControlError
from .stats import read_stats, summarize
from .target import dns_target

MIN_QUERIES_FOR_RATIOS = 50
# unbound-checkconf parses every blocklist; with ~200,000 blocked names it
# takes seconds. Its verdict only changes when a file it reads changes, so
# it is reused until one does, and re-run at least this often regardless.
CHECK_REUSE_SECONDS = 30 * 60

# config path -> (fingerprint, when checked, result)
_checks: dict[str, tuple[tuple, float, CommandResult]] = {}


@dataclass
class Finding:
    status: str  # "ok" | "warning" | "critical"
    title: str
    detail: str


def _fingerprint(settings: Settings) -> tuple:
    """Path, modification time and size of every file that can change what
    unbound-checkconf says: Unbound's config tree (includes, certificates),
    the blocklist zones and the checker itself."""
    roots = {Path("/etc/unbound"), settings.unbound_conf_path.parent, settings.unbound_tls_dir, settings.unbound_rpz_dir}
    checker = shutil.which("unbound-checkconf")
    files = {Path(checker)} if checker else set()
    for root in roots:
        files.update(path for path in root.rglob("*") if path.is_file())
    entries = []
    for path in sorted(files):
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append((str(path), stat.st_mtime_ns, stat.st_size))
    return tuple(entries)


async def _checked_config(settings: Settings) -> CommandResult:
    key = str(settings.unbound_conf_path)
    fingerprint = _fingerprint(settings)
    cached = _checks.get(key)
    if cached and cached[0] == fingerprint and time.time() - cached[1] < CHECK_REUSE_SECONDS:
        return cached[2]
    result = await check_live_config(settings, dns_target(settings))
    _checks[key] = (fingerprint, time.time(), result)
    return result


async def check_dns(settings: Settings) -> list[Finding]:
    target = dns_target(settings)
    findings: list[Finding] = []

    state = await service_status(settings, target)
    findings.append(
        Finding("ok" if state == "active" else "critical", _("Service"), _("{service} is {state}", service=settings.unbound_service_name, state=state))
    )

    checked = await _checked_config(settings)
    output = (checked.stderr or checked.stdout).strip()
    findings.append(
        Finding(
            "ok" if checked.ok else ("warning" if checked.command_missing else "critical"),
            _("Configuration"),
            output or (_("unbound-checkconf found no errors") if checked.ok else _("unbound-checkconf failed")),
        )
    )

    try:
        summary = summarize(await read_stats(settings))
    except UnboundControlError as exc:
        findings.append(Finding("warning", _("Control socket"), _("statistics are unavailable: {error}", error=exc)))
        summary = None
    else:
        findings.append(Finding("ok", _("Control socket"), _("answering; {n} queries since start", n=summary.queries)))
        if summary.queries >= MIN_QUERIES_FOR_RATIOS:
            failed = summary.rcodes.get("SERVFAIL", 0)
            if failed / summary.queries > 0.05:
                findings.append(
                    Finding(
                        "warning",
                        _("SERVFAIL answers"),
                        _(
                            "{failed} of {total} answers were SERVFAIL ({percent}); look for upstream or DNSSEC problems in the log",
                            failed=failed,
                            total=summary.queries,
                            percent=f"{failed / summary.queries:.0%}",
                        ),
                    )
                )
        if summary.bogus:
            findings.append(Finding("warning", _("DNSSEC"), _("{n} answers failed DNSSEC validation", n=summary.bogus)))

    path = settings.unbound_conf_path
    config = parse_dns_config(path.read_text()) if path.exists() and path.read_text().strip() else None
    if config is None:
        findings.append(Finding("warning", _("Managed file"), _("{path} does not exist; Unbound runs on its packaged defaults", path=path)))
        return findings

    if any(subnet in ("0.0.0.0/0", "::/0") and action.startswith("allow") for subnet, action in config.access):
        findings.append(Finding("warning", _("Open resolver"), _("queries are allowed from every address")))
    if not config.log_queries:
        findings.append(Finding("warning", _("Query log"), _("query logging is off, so the query log and top lists stay empty")))
    if config.dot or config.doh:
        cert = read_cert(Path(config.tls_cert))
        if cert is None:
            findings.append(Finding("critical", _("Certificate"), _("{path} cannot be read", path=config.tls_cert)))
        elif cert.days_left < 0:
            findings.append(Finding("critical", _("Certificate"), _("the DNS-over-TLS/HTTPS certificate has expired")))
        elif cert.days_left < 30:
            findings.append(Finding("warning", _("Certificate"), _("the DNS-over-TLS/HTTPS certificate expires in {days} days", days=cert.days_left)))
        else:
            findings.append(Finding("ok", _("Certificate"), _("valid for {days} more days", days=cert.days_left)))
    return findings

