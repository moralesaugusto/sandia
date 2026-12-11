"""The post-apply rollback window: for a few minutes after a change is
applied, every page offers to keep it or roll it back to the backup taken
just before it. Nothing reverts on its own - the record is only an offer.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass

from . import advanced
from .config import Settings
from .dhcpd.backend import file_sha
from .dns.target import target_for


@dataclass
class LastApply:
    backup: str
    applied_at: float
    username: str
    action: str
    installed_sha: str
    target: str = "dhcp"
    window: int = 600  # seconds, as chosen when it was applied

    @property
    def minutes_left(self) -> int:
        return max(1, round((self.applied_at + self.window - time.time()) / 60))


def _last_apply_path(settings: Settings, target: str):
    return settings.data_dir / ("last-apply-dns.json" if target == "dns" else "last-apply.json")


def _sha(settings: Settings, target: str) -> str:
    return file_sha(target_for(settings, target).conf_path)


def record_apply(settings: Settings, backup: str, username: str, action: str, target: str = "dhcp") -> None:
    record = LastApply(
        backup=backup, applied_at=time.time(), username=username, action=action, installed_sha=_sha(settings, target), target=target,
        window=advanced.get(settings).rollback_seconds,
    )
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    _last_apply_path(settings, target).write_text(json.dumps(asdict(record)))


def clear_apply(settings: Settings, target: str = "dhcp") -> None:
    _last_apply_path(settings, target).unlink(missing_ok=True)


def rollback_offer(settings: Settings, target: str = "dhcp") -> LastApply | None:
    """The last apply, while it can still be rolled back from the banner:
    within the window, and the live config is still what it installed (a
    later change or a manual edit ends the offer)."""
    path = _last_apply_path(settings, target)
    if not path.is_file():
        return None
    record = LastApply(**json.loads(path.read_text()))
    if record.applied_at < time.time() - record.window or record.installed_sha != _sha(settings, target):
        return None
    if not (settings.backup_dir / record.backup).is_file():
        return None
    return record
