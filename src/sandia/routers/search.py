from fastapi import APIRouter, Depends, Request

from ..config import Settings, get_settings
from ..i18n import _
from ..models import User
from ..rendering import render
from ..security import require_login

router = APIRouter()

MAX_RESULTS = 12


def _entries(user: User, settings: Settings) -> list[tuple[str, str, str, str]]:
    """(label, href, section, English keywords) for every page and setting the
    sidebar search can open. Data (leases, devices, domains) has its own search."""
    dhcp, dns = settings.dhcp_enabled, bool(settings.dns_enabled)
    pages = [(_("Dashboard"), "/", "", "home overview status")]
    if dhcp:
        pages += [
            (_("Devices"), "/devices", "", "clients hosts"),
            (_("Subnets"), "/subnets", "", "networks pools ranges map"),
            (_("Reservations"), "/reservations", _("DHCP"), "fixed address static ip"),
            (_("Leases"), "/leases", _("DHCP"), "addresses assigned"),
            (_("Interfaces"), "/interfaces", _("DHCP"), "network cards listen"),
        ]
        if user.role in ("admin", "operator"):
            pages.append((_("Global Settings"), "/settings", _("DHCP"), "general global lease time domain authoritative"))
        pages.append((_("Raw Config"), "/config/raw", _("DHCP"), "edit file kea json"))
    if dns:
        pages += [
            (_("Overview"), "/dns", _("DNS"), "queries chart upstream speed answer time"),
            (_("Query Log"), "/dns/queries", _("DNS"), "queries history domains clients"),
            (_("Rules"), "/dns/rules", _("DNS"), "block allow custom adguard"),
            (_("Blocked Services"), "/dns/services", _("DNS"), "categories social gaming streaming tiktok adguard"),
            (_("Blocklists"), "/dns/blocklists", _("DNS"), "ads trackers lists rpz"),
            (_("Rewrites"), "/dns/records", _("DNS"), "local records a ptr override"),
            (_("Settings"), "/dns/settings", _("DNS"), "unbound resolver"),
        ]
        if user.role == "admin":
            pages.append((_("Integrations"), "/dns/integrations", _("DNS"), "lease sync dhcp hostnames"))
        pages.append((_("Raw Config"), "/dns/raw", _("DNS"), "edit file unbound"))
    pages += [
        (_("Overview"), "/diagnostics", _("Diagnostics"), "troubleshoot checks"),
        (_("Event Log"), "/diagnostics/events", _("Diagnostics"), "dhcp events journal"),
        (_("Wall of Shame"), "/diagnostics/wall-of-shame", _("Diagnostics"), "offenders nak abandoned blocked failed"),
    ]
    system = _("System")
    pages += [
        (_("Service Status"), "/service", system, "restart enable disable boot kea unbound dhcp dns"),
        (_("Backups"), "/backups", system, "restore rollback snapshots"),
    ]
    if user.role == "admin":
        pages += [
            (_("Certificates"), "/settings/certificates", system, "let's encrypt letsencrypt https tls ssl certbot trusted renew dot doh"),
            (_("Advanced options"), "/settings/advanced", system, "rollback banner backups kept log window sampling page size session timeout"),
            (_("AI Settings"), "/settings/ai", system, "assistant model api key ollama"),
            (_("Users"), "/users", system, "accounts roles admin operator viewer"),
        ]
    if user.role in ("admin", "operator"):
        pages += [
            (_("Audit Log"), "/audit", system, "history changes who"),
            (_("Pending review"), "/config/pending", "", "unapplied staged changes"),
        ]
    pages += [
        (_("About"), "/about", system, "version"),
        (_("Change password"), "/account/password", "", "account"),
    ]
    option = _("Option")
    if dhcp:
        pages += [
            (_("Default lease time (s)"), "/settings", option, "lease time seconds"),
            (_("Max lease time (s)"), "/settings", option, "lease time seconds maximum"),
            (_("Domain name"), "/settings", option, "domain search suffix"),
            (_("Domain name servers (comma separated)"), "/settings", option, "dns servers option 6"),
            (_("NTP servers (comma separated)"), "/settings", option, "time servers"),
            (_("Authoritative"), "/settings", option, "dhcpnak"),
        ]
    if dns:
        pages += [
            (_("Upstream resolvers"), "/dns/settings", option, "forwarders forward dns over tls 1.1.1.1"),
            (_("Listening and access"), "/dns/settings", option, "interface port access control allowed clients"),
            (_("Encrypted DNS"), "/dns/settings", option, "doh dot https tls 853 443"),
            (_("Encrypted DNS certificate"), "/dns/settings", option, "tls key pem"),
            (_("Statistics and query history"), "/dns/settings", option, "retention days wipe reset"),
            (_("Behavior"), "/dns/settings", option, "prefetch qname minimisation hide identity version log queries"),
        ]
    return pages


@router.get("/search/suggest")
async def search_suggest(
    request: Request,
    user: User = Depends(require_login),
    settings: Settings = Depends(get_settings),
    q: str = "",
):
    needle = q.strip().lower()
    results = []
    if needle:
        for label, href, section, keywords in _entries(user, settings):
            if all(word in f"{label} {section} {keywords}".lower() for word in needle.split()):
                results.append({"label": label, "href": href, "section": section})
    return render(request, "search/_suggestions.html", user=user, query=q.strip(), results=results[:MAX_RESULTS])
