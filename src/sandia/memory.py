"""Memory the managed services use: resident size of each process (what the
kernel really holds for it) and the machine's total and available memory."""

import os
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .dhcpd.apply import _run


@dataclass
class Machine:
    total: int
    available: int

    @property
    def used_percent(self) -> int:
        return round((self.total - self.available) / self.total * 100) if self.total else 0


def _kib(text: str, key: str) -> int | None:
    for line in text.splitlines():
        if line.startswith(key + ":"):
            return int(line.split()[1]) * 1024
    return None


def rss(pid: int) -> int | None:
    try:
        return _kib(Path(f"/proc/{pid}/status").read_text(), "VmRSS")
    except (OSError, ValueError):
        return None


async def service_rss(unit: str) -> int | None:
    """Resident memory of a systemd service's main process, None when it is
    not running or not installed."""
    result = await _run("systemctl", "show", "-p", "MainPID", "--value", unit)
    pid = int(result.stdout.strip() or 0) if result.ok and result.stdout.strip().isdigit() else 0
    return rss(pid) if pid else None


def machine() -> Machine | None:
    try:
        text = Path("/proc/meminfo").read_text()
        return Machine(_kib(text, "MemTotal") or 0, _kib(text, "MemAvailable") or 0)
    except (OSError, ValueError):
        return None


async def usage(settings: Settings, kea: bool, unbound: bool) -> dict:
    """{"services": [(name, bytes or None, page with the details, colour)],
    "machine": Machine | None, "split": see split()}. In dummy mode the daemons are not running, so they get
    fixed example values."""
    dhcp = "Kea" if settings.dhcp_backend == "kea" else "isc-dhcp-server"
    services = [("Sandia", rss(os.getpid()), "/about", "bg-sky-400")]
    if kea:
        services.append((dhcp, 24 * 2**20 if settings.dummy_data else await service_rss(settings.service_name), "/service", "bg-emerald-400"))
    if unbound:
        services.append(("Unbound", 188 * 2**20 if settings.dummy_data else await service_rss(settings.unbound_service_name), "/dns/settings", "bg-pink-400"))
    box = machine()
    return {"services": services, "machine": box, "split": split(services, box)}


def split(services: list, box: Machine | None) -> list[tuple[str, int, str]]:
    """The machine's memory as (name, bytes, colour) parts that add up to its
    total: each service, everything else in use, and what is free."""
    if not box or not box.total:
        return []
    parts = [(name, size, color) for name, size, _href, color in services if size]
    other = max(0, box.total - box.available - sum(size for _name, size, _color in parts))
    return parts + [("Other", other, "bg-slate-500"), ("Free", box.available, "bg-slate-800")]
