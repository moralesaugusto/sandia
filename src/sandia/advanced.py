"""Options that tune how Sandia behaves, kept in one small file in the data
directory (like the DNS retention). Each value must be one of its choices;
anything else falls back to the default."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields

from .config import Settings

CHOICES: dict[str, tuple] = {
    "rollback_banner": (True, False),
    "rollback_minutes": (5, 10, 30, 60),
    "backups_kept": (0, 10, 25, 50, 100),  # 0 keeps them all
    "dhcp_log_mb": (1, 2, 5, 10),
    "dns_log_lines": (30_000, 60_000, 120_000, 250_000),
    "sample_seconds": (30, 60, 300),
    "page_size": (50, 100, 250, 500),
    "session_hours": (1, 8, 24, 168, 336),
}


@dataclass
class Advanced:
    rollback_banner: bool = True
    rollback_minutes: int = 10
    backups_kept: int = 0
    dhcp_log_mb: int = 2
    dns_log_lines: int = 60_000
    sample_seconds: int = 60
    page_size: int = 250
    session_hours: int = 336  # 14 days, what the cookie lasted before this option

    @property
    def rollback_seconds(self) -> int:
        return self.rollback_minutes * 60

    @property
    def dhcp_log_bytes(self) -> int:
        return self.dhcp_log_mb * 1_000_000

    @property
    def dhcp_journal_lines(self) -> int:
        return self.dhcp_log_mb * 10_000

    @property
    def dns_log_bytes(self) -> int:
        return self.dns_log_lines * 133  # about 133 bytes per logged line


def _path(settings: Settings):
    return settings.data_dir / "advanced.json"


def get(settings: Settings) -> Advanced:
    try:
        saved = json.loads(_path(settings).read_text())
    except (OSError, ValueError):
        saved = {}
    options = Advanced()
    for field in fields(Advanced):
        if isinstance(saved, dict) and saved.get(field.name) in CHOICES[field.name]:
            setattr(options, field.name, saved[field.name])
    return options


def save(settings: Settings, options: Advanced) -> None:
    _path(settings).parent.mkdir(parents=True, exist_ok=True)
    _path(settings).write_text(json.dumps(asdict(options)))
