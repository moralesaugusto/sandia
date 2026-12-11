from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .. import advanced
from ..config import Settings
from .ast import DhcpdConfig
from .backend import get_backend, live_config_text
from .kea_ctrl import KeaControlError, send_command
from .parser import ParseError


@dataclass
class CommandResult:
    ok: bool
    stdout: str
    stderr: str
    # True only when the command itself couldn't be found/executed (e.g.
    # `dhcpd` not installed) - distinct from the command running and
    # reporting a real failure. Diagnostics needs this distinction to avoid
    # claiming "config is invalid" when it actually just couldn't check.
    command_missing: bool = False


@dataclass(frozen=True)
class ConfigTarget:
    """One managed config file and the service that reads it: the DHCP
    server's, or Unbound's (dns/target.py). The apply/rollback pipeline below
    is the same for both."""

    name: str  # "dhcp" | "dns"
    conf_path: Path
    backup_prefix: str
    service_name: str
    validator: str
    check_args: Callable[[Path], tuple[str, ...]]
    # (old text, new text) -> result of reloading the service without a
    # restart, or None when it has to be restarted instead.
    reload: Callable[[str, str], Awaitable[CommandResult | None]] | None = None
    # Run on the whole installed configuration before the service loads it,
    # for problems a check of the staged file alone cannot see.
    tree_check: tuple[str, ...] | None = None


@dataclass
class ApplyResult:
    ok: bool
    stage: str  # "check" or "apply" when failed, "" on success
    output: str
    # The pre-change backup, on success - what the rollback banner restores.
    backup: Path | None = None


async def _run(*args: str) -> CommandResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError as exc:
        return CommandResult(ok=False, stdout="", stderr=str(exc), command_missing=True)
    stdout, stderr = await proc.communicate()
    return CommandResult(ok=proc.returncode == 0, stdout=stdout.decode(), stderr=stderr.decode())


# SEC-2026-02 (fixed): apply, restore and rollback each read the live
# config, install a new one and record what they did. Interleaved, two of
# them could validate one file and install another or record the wrong
# rollback target, so the routes hold this lock for the whole operation.
# Sandia runs as a single uvicorn process, so an in-process lock is enough.
config_lock = asyncio.Lock()


def dir_problem(settings: Settings, directory: Path) -> str | None:
    """Why Sandia will not write into directory, or None if it will.

    Another local account could swap files in a directory it owns or can
    write to, and replace a validated file before it is installed
    (SEC-2026-02). Dummy mode's paths are a per-user sandbox, so it is
    exempt."""
    if settings.dummy_data or not directory.exists():
        return None
    st = directory.stat()
    if st.st_uid in (0, os.geteuid()) and not st.st_mode & 0o022:
        return None
    message = (
        f"refusing to write in {directory}: it must be owned by root or the Sandia user "
        f"and not writable by group or others (it is owned by uid {st.st_uid}, mode {st.st_mode & 0o777:o})"
    )
    if directory.name == "unbound":
        message += f". Fix it with: chown root:root {directory} && chmod 755 {directory}"
    elif directory.name == "kea":
        message += f". Debian's kea package creates it owned by _kea; fix it with: chown root:_kea {directory} && chmod 750 {directory}"
    return message


def _check_dir(settings: Settings, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o755)
    if problem := dir_problem(settings, directory):
        raise OSError(problem)


def dhcp_target(settings: Settings) -> ConfigTarget:
    backend = get_backend(settings)

    async def reload(_old: str, _new: str) -> CommandResult | None:
        if backend.name != "kea" or settings.dummy_data or not settings.kea_control_socket.exists():
            return None
        return await _reload_kea(settings)

    return ConfigTarget(
        name="dhcp",
        conf_path=settings.dhcpd_conf_path,
        backup_prefix=backend.backup_prefix,
        service_name=settings.service_name,
        validator=backend.validator,
        check_args=backend.check_args,
        reload=reload,
    )


@contextmanager
def _staged(settings: Settings, text: str, target: ConfigTarget | None = None) -> Iterator[Path]:
    """A private staging file next to the live config (see
    Settings.staging_dir), deleted afterwards. Each operation gets its own
    exclusively created file with a random name, so concurrent requests
    never share one and nothing can be planted at a predictable path
    (SEC-2026-02, fixed)."""
    directory = (target.conf_path if target else settings.dhcpd_conf_path).parent
    _check_dir(settings, directory)
    fd, name = tempfile.mkstemp(prefix=".sandia-staged-", suffix=".conf", dir=directory)
    path = Path(name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        yield path
    finally:
        path.unlink(missing_ok=True)


async def _check(settings: Settings, path: Path, target: ConfigTarget | None = None) -> CommandResult:
    target = target or dhcp_target(settings)
    if settings.dummy_data:
        return CommandResult(ok=True, stdout=f"dummy mode: skipping {target.validator} check", stderr="")
    return await _run(*target.check_args(path))


async def validate_text(settings: Settings, text: str, target: ConfigTarget | None = None) -> CommandResult:
    """Validate a proposed config without installing it."""
    try:
        with _staged(settings, text, target) as path:
            return await _check(settings, path, target)
    except OSError as exc:
        return CommandResult(ok=False, stdout="", stderr=str(exc))


async def check_live_config(settings: Settings, target: ConfigTarget | None = None) -> CommandResult:
    """Validate the config file actually on disk, read-only."""
    target = target or dhcp_target(settings)
    if not settings.dummy_data and not target.conf_path.exists():
        return CommandResult(ok=False, stdout="", stderr=f"{target.conf_path} does not exist")
    return await _check(settings, target.conf_path, target)


def _install(staged: Path, target: Path) -> None:
    # Rename the validated file itself over the target: what was checked is
    # exactly what gets installed (SEC-2026-02), and a crash mid-way leaves
    # the live config intact instead of truncated.
    staged.chmod(target.stat().st_mode & 0o7777 if target.exists() else 0o644)
    os.replace(staged, target)


def _backup(settings: Settings, target: ConfigTarget) -> Path | None:
    """Copy the live config into a new backup file (None if there is no live
    config). "x" mode creates the file exclusively and never follows a
    symlink planted at its name."""
    if not target.conf_path.exists():
        return None
    _check_dir(settings, settings.backup_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S%f")
    backup = settings.backup_dir / f"{target.backup_prefix}.{stamp}"
    with target.conf_path.open("rb") as src, backup.open("xb") as dst:
        shutil.copyfileobj(src, dst)
    keep = advanced.get(settings).backups_kept
    if keep:
        for old in sorted(settings.backup_dir.glob(f"{target.backup_prefix}.*"))[:-keep]:
            old.unlink(missing_ok=True)
    return backup


async def _reload_kea(settings: Settings) -> CommandResult:
    """config-reload: Kea re-reads its config file without a restart. If the
    new config is rejected Kea keeps serving with the old one."""
    try:
        response = await send_command(settings.kea_control_socket, "config-reload")
    except KeaControlError as exc:
        return CommandResult(ok=False, stdout="", stderr=str(exc))
    text = str(response.get("text", ""))
    if response.get("result") == 0:
        return CommandResult(ok=True, stdout=text, stderr="")
    return CommandResult(ok=False, stdout="", stderr=text or f"config-reload failed (result {response.get('result')})")


async def _load_installed(settings: Settings, target: ConfigTarget, old: str, new: str) -> tuple[str | None, bool]:
    """Make the service load the installed config - a reload when the target
    offers one, else a restart - and confirm it's running. Returns (None on
    success or the reason it failed, whether it was a reload)."""
    if target.tree_check and not settings.dummy_data:
        checked = await _run(*target.tree_check)
        if not checked.ok:
            return (checked.stderr or checked.stdout).strip() or f"{target.tree_check[0]} failed", True
    reloaded = await target.reload(old, new) if target.reload else None
    loaded = reloaded if reloaded is not None else await restart_service(settings, target)
    if not loaded.ok:
        reason = (loaded.stderr or loaded.stdout).strip() or "systemctl restart failed"
        return reason + await _journal_tail(settings, target), reloaded is not None
    status = await _settled_status(settings, target)
    if status != "active":
        return f"{target.service_name} is '{status}' after restart" + await _journal_tail(settings, target), reloaded is not None
    return None, reloaded is not None


async def _journal_tail(settings: Settings, target: ConfigTarget, lines: int = 8) -> str:
    """The service's own last log lines. systemctl only says that the start
    failed; the reason (a port in use, an unreadable key) is in the journal."""
    if settings.dummy_data:
        return ""
    result = await _run("journalctl", "-u", _service_name(settings, target), "-n", str(lines), "--no-pager", "-o", "cat")
    return f"\nLast log lines of {target.service_name}:\n{result.stdout.strip()}" if result.ok and result.stdout.strip() else ""


SETTLE_SECONDS = 90


async def _settled_status(settings: Settings, target: ConfigTarget) -> str:
    """The service state once systemd is done starting or reloading it. A
    resolver loading hundreds of thousands of blocklist rules is 'reloading'
    or 'activating' for many seconds, which is not a failure."""
    status = await service_status(settings, target)
    waited = 0
    while status in ("activating", "reloading") and waited < SETTLE_SECONDS:
        await asyncio.sleep(1)
        waited += 1
        status = await service_status(settings, target)
    return status


async def apply_new_config(settings: Settings, new_text: str, target: ConfigTarget | None = None) -> ApplyResult:
    """Stage -> validate -> install -> restart -> verify. The live config is
    only ever touched after validation succeeds; if the service doesn't come
    back up on the new config, the previous one is restored and the service
    restarted on it. Callers hold config_lock."""
    target = target or dhcp_target(settings)
    old_text = target.conf_path.read_text() if target.conf_path.exists() else ""
    try:
        with _staged(settings, new_text, target) as staged:
            checked = await _check(settings, staged, target)
            if not checked.ok:
                return ApplyResult(ok=False, stage="check", output=checked.stderr or checked.stdout)
            backup = _backup(settings, target)
            _install(staged, target.conf_path)
    except OSError as exc:
        return ApplyResult(ok=False, stage="apply", output=str(exc))

    failure, reloaded = await _load_installed(settings, target, old_text, new_text)
    if failure is None:
        action = "reloaded its configuration" if reloaded else "restarted"
        return ApplyResult(ok=True, stage="", output=f"installed; {target.service_name} {action}", backup=backup)

    if backup is None:
        return ApplyResult(
            ok=False,
            stage="restart",
            output=f"{failure}\nThere was no previous config to roll back to; the new config is still installed.",
        )
    try:
        with _staged(settings, backup.read_text(), target) as staged:
            _install(staged, target.conf_path)
    except OSError as exc:
        return ApplyResult(ok=False, stage="restart", output=f"{failure}\nRollback failed: {exc}")
    # The failed config never loaded, so a reload would be a no-op for some
    # settings; the service gets the restored file the same way.
    rollback_failure, _ = await _load_installed(settings, target, new_text, old_text)
    if rollback_failure is None:
        rollback = f"Rolled back to the previous config ({backup.name}); {target.service_name} is running again."
    else:
        rollback = f"Rolled back to the previous config ({backup.name}), but the service still failed: {rollback_failure}"
    return ApplyResult(ok=False, stage="restart", output=f"{failure}\n{rollback}")


def render_config_text(settings: Settings, config: DhcpdConfig) -> str:
    """An edited config model in the backend's own format (dhcpd.conf, or a
    minimal patch of kea-dhcp4.conf). Raises ParseError/ValueError when the
    edit can't be written."""
    return get_backend(settings).render_config(live_config_text(settings) or "", config)


async def apply_config(settings: Settings, config: DhcpdConfig) -> ApplyResult:
    """Render an edited config model, then run the same validate/install/
    verify pipeline as a raw edit."""
    try:
        text = render_config_text(settings, config)
    except (ParseError, ValueError) as exc:
        return ApplyResult(ok=False, stage="check", output=str(exc))
    return await apply_new_config(settings, text)


def _service_name(settings: Settings, target: ConfigTarget | None) -> str:
    return target.service_name if target else settings.service_name


async def restart_service(settings: Settings, target: ConfigTarget | None = None) -> CommandResult:
    if settings.dummy_data:
        return CommandResult(ok=True, stdout="dummy mode: service restarted (simulated)", stderr="")
    return await _run("systemctl", "restart", _service_name(settings, target))


async def enable_service(settings: Settings, target: ConfigTarget | None = None) -> CommandResult:
    if settings.dummy_data:
        return CommandResult(ok=True, stdout="dummy mode: service enabled (simulated)", stderr="")
    return await _run("systemctl", "enable", _service_name(settings, target))


async def disable_service(settings: Settings, target: ConfigTarget | None = None) -> CommandResult:
    if settings.dummy_data:
        return CommandResult(ok=True, stdout="dummy mode: service disabled (simulated)", stderr="")
    return await _run("systemctl", "disable", _service_name(settings, target))


async def service_status(settings: Settings, target: ConfigTarget | None = None) -> str:
    if settings.dummy_data:
        return "active"
    result = await _run("systemctl", "is-active", _service_name(settings, target))
    return result.stdout.strip() or "unknown"


async def service_is_enabled(settings: Settings, target: ConfigTarget | None = None) -> bool:
    if settings.dummy_data:
        return True
    result = await _run("systemctl", "is-enabled", _service_name(settings, target))
    return result.ok
