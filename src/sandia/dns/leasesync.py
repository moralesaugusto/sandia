"""Experimental: copy Kea's lease file from the machine that runs Kea, so the
DNS pages can show the MAC address and vendor of clients when Sandia runs on
a different host.

The file is read over SSH with a key Sandia generates (only the public half
is ever shown). ssh is run with an argument list, never a shell string, the
host key is remembered on first use and checked after that, and the host,
user and path are validated before they reach the command line.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import asdict, dataclass

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..config import Settings
from ..dhcpd.kea import parse_kea_lease_history, parse_kea_leases

log = logging.getLogger(__name__)

DEFAULT_PATH = "/var/lib/kea/kea-leases4.csv"
SCHEDULES = {"off": 0, "15m": 900, "hourly": 3600, "daily": 86400}
MAX_BYTES = 32 * 1024 * 1024
TIMEOUT = 30


class SyncError(Exception):
    pass


@dataclass
class SyncConfig:
    host: str = ""
    port: int = 22
    user: str = ""
    path: str = DEFAULT_PATH
    schedule: str = "off"
    last_try: int = 0
    last_ok: int = 0
    last_error: str = ""
    leases: int = 0


def _dir(settings: Settings):
    return settings.data_dir / "lease-sync"


def _file(settings: Settings, name: str):
    return _dir(settings) / name


def load(settings: Settings) -> SyncConfig:
    try:
        raw = json.loads(_file(settings, "config.json").read_text())
        return SyncConfig(**{k: v for k, v in raw.items() if k in SyncConfig.__dataclass_fields__})
    except (OSError, ValueError, TypeError):
        return SyncConfig()


def save(settings: Settings, config: SyncConfig) -> None:
    _dir(settings).mkdir(parents=True, exist_ok=True, mode=0o700)
    _file(settings, "config.json").write_text(json.dumps(asdict(config)))


def validate(host: str, port: int, user: str, path: str, schedule: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|[0-9A-Fa-f:]+", host or ""):
        raise ValueError("Enter the host name or IP address of the machine that runs Kea.")
    if not 1 <= port <= 65535:
        raise ValueError("The port must be between 1 and 65535.")
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user or ""):
        raise ValueError("Enter the user name to log in as on that machine.")
    if not re.fullmatch(r"/[A-Za-z0-9_./-]{1,200}", path or "") or ".." in path:
        raise ValueError("Enter the absolute path of the lease file, for example /var/lib/kea/kea-leases4.csv.")
    if schedule not in SCHEDULES:
        raise ValueError("Unknown schedule.")


def generate_key(settings: Settings) -> str:
    """A new Ed25519 key. The private half stays in the data directory (0600);
    the public line is returned for the other machine's authorized_keys."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()
    )
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    _dir(settings).mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(_file(settings, "id_ed25519"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(private)
    line = public.decode() + " sandia-lease-sync"
    _file(settings, "id_ed25519.pub").write_text(line + "\n")
    return line


def public_key(settings: Settings) -> str:
    try:
        return _file(settings, "id_ed25519.pub").read_text().strip()
    except OSError:
        return ""


def authorized_line(settings: Settings, config: SyncConfig) -> str:
    """The public key limited to reading the one file: nothing else can be
    done with it on the Kea machine."""
    key = public_key(settings)
    return f'restrict,command="cat {config.path}" {key}' if key else ""


def install_commands(settings: Settings, config: SyncConfig) -> str:
    """What to paste into a shell on the Kea machine, as the user Sandia logs in as."""
    line = authorized_line(settings, config)  # validated path and a base64 key: safe inside single quotes
    if not line:
        return ""
    return (
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh\n"
        f"echo '{line}' >> ~/.ssh/authorized_keys\n"
        "chmod 600 ~/.ssh/authorized_keys"
    )


# ssh's own error text -> what usually causes it. Shown next to the error, never instead of it.
HINTS = (
    ("REMOTE HOST IDENTIFICATION HAS CHANGED", "The machine's host key changed since the first connection. If that is expected, save the host or port again here to trust the new key."),
    ("Host key verification failed", "The machine's host key does not match the one remembered. Save the host or port again here to trust it afresh."),
    ("Permission denied", "The Kea machine refused the key. Check that the command above was run as this user, and that the user name here is right."),
    ("Connection refused", "Nothing is listening on that port. Check the host and the SSH port."),
    ("timed out", "The machine did not answer. Check the host, the port and any firewall."),
    ("Could not resolve", "The host name was not found. Use its IP address, or check the name."),
    ("No route to host", "This machine cannot reach that address."),
    ("No such file", "The lease file path does not exist on that machine."),
)  # fmt: skip


def hint(error: str) -> str:
    return next((text for needle, text in HINTS if needle.lower() in error.lower()), "")


async def _ssh(settings: Settings, config: SyncConfig) -> str:
    if not _file(settings, "id_ed25519").exists():
        raise SyncError("Generate a key first.")
    command = [
        "ssh", "-i", str(_file(settings, "id_ed25519")), "-p", str(config.port),
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={_file(settings, 'known_hosts')}",
        "--", f"{config.user}@{config.host}", "cat", config.path,
    ]  # fmt: skip
    try:
        proc = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    except FileNotFoundError as exc:
        raise SyncError("The ssh program is not installed on this machine.") from exc
    except TimeoutError as exc:
        proc.kill()
        raise SyncError("Timed out waiting for the other machine.") from exc
    if proc.returncode != 0:
        raise SyncError(stderr.decode(errors="replace").strip()[-300:] or f"ssh exited with {proc.returncode}")
    if len(stdout) > MAX_BYTES:
        raise SyncError("The lease file is larger than 32 MB.")
    return stdout.decode(errors="replace")


async def fetch(settings: Settings) -> int:
    """Copies the file now; returns the number of leases in it. The outcome is
    kept so the page can show it."""
    config = load(settings)
    config.last_try = int(time.time())
    try:
        text = await _ssh(settings, config)
        leases = parse_kea_leases(text)
        if not leases and "address" not in text:
            raise SyncError("The file does not look like a Kea lease file.")
        target = _file(settings, "kea-leases4.csv")
        temporary = target.with_suffix(".tmp")
        temporary.write_text(text)
        temporary.replace(target)
        config.last_ok, config.last_error, config.leases = config.last_try, "", len(leases)
    except SyncError as exc:
        config.last_error = str(exc)
        save(settings, config)
        raise
    save(settings, config)
    return len(leases)


def macs(settings: Settings) -> dict[str, str]:
    """Client address -> MAC from the copied file, history first so the latest wins."""
    try:
        text = _file(settings, "kea-leases4.csv").read_text()
    except OSError:
        return {}
    found = {lease.ip: lease.mac for lease in parse_kea_lease_history(text) if lease.mac}
    found.update({lease.ip: lease.mac for lease in parse_kea_leases(text) if lease.mac})
    return found


async def sync_forever(settings: Settings) -> None:
    """Background task: copy the file when the schedule says it is due."""
    while True:
        config = load(settings)
        interval = SCHEDULES.get(config.schedule, 0)
        if interval and config.host and time.time() - config.last_try >= interval:
            try:
                await fetch(settings)
            except SyncError as exc:
                log.warning("lease sync failed: %s", exc)
        await asyncio.sleep(60)
