"""unbound-control, run as a subprocess with an argument list (never a
shell string). Every failure is returned with Unbound's own text."""

from __future__ import annotations

import asyncio

from ..config import Settings

TIMEOUT_SECONDS = 15


class UnboundControlError(Exception):
    pass


async def run_control(settings: Settings, *args: str) -> str:
    """Output of `unbound-control <args>`. In dummy mode only stats_noreset
    is answered, from the seeded file, and `stats` (which resets the
    counters) zeroes it."""
    if settings.dummy_data:
        path = settings.dns_dummy_stats_path
        if args[:1] == ("stats_noreset",) and path.exists():
            return path.read_text()
        if args[:1] == ("stats",) and path.exists():
            text = path.read_text()
            path.write_text(
                "".join(
                    line
                    if line.startswith("time.") or "=" not in line
                    else line.partition("=")[0] + "=0\n"
                    for line in text.splitlines(keepends=True)
                )
            )
            return text
        if args[:1] == ("list_auth_zones",):  # every enabled blocklist counts as loaded
            from .config_file import parse_dns_config

            text = (
                settings.unbound_conf_path.read_text()
                if settings.unbound_conf_path.exists()
                else ""
            )
            return "".join(
                f"{b.name}.\tserial 1 since 1700000000 2023-11-14T22:13:20\n"
                for b in parse_dns_config(text).blocklists
                if b.enabled
            )
        return "ok"
    command = ("unbound-control", "-s", str(settings.unbound_control_socket), *args)
    try:
        proc = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), TIMEOUT_SECONDS)
    except (OSError, TimeoutError) as exc:
        raise UnboundControlError(f"unbound-control {args[0]}: {exc}") from exc
    if proc.returncode != 0:
        raise UnboundControlError(
            (stderr or stdout).decode(errors="replace").strip()
            or f"unbound-control {args[0]} failed"
        )
    return stdout.decode(errors="replace")
