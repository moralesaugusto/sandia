"""How long Sandia keeps DNS statistics history and shows logged queries."""

from ..config import Settings

CHOICES = (1, 7, 30, 90)  # days
DEFAULT = 30


def _path(settings: Settings):
    return settings.data_dir / "dns-retention"


def get(settings: Settings) -> int:
    try:
        days = int(_path(settings).read_text())
    except (OSError, ValueError):
        return DEFAULT
    return days if days in CHOICES else DEFAULT


def save(settings: Settings, days: int) -> None:
    _path(settings).parent.mkdir(parents=True, exist_ok=True)
    _path(settings).write_text(str(days))
