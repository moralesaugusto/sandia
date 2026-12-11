"""The Unbound ConfigTarget for the shared apply/rollback pipeline
(dhcpd/apply.py)."""

from __future__ import annotations

from ..config import Settings
from ..dhcpd import apply as apply_module
from ..dhcpd.apply import CommandResult, ConfigTarget
from .config_file import needs_restart


def target_for(settings: Settings, name: str) -> ConfigTarget:
    """The managed config named "dhcp" or "dns"."""
    return dns_target(settings) if name == "dns" else apply_module.dhcp_target(settings)


def dns_target(settings: Settings) -> ConfigTarget:
    async def reload(old: str, new: str) -> CommandResult | None:
        # Only the control socket can reload; without it (or for settings
        # that are read at start-up only) the pipeline restarts the service.
        if (
            settings.dummy_data
            or not settings.unbound_control_socket.exists()
            or needs_restart(old, new)
        ):
            return None
        return await apply_module._run(
            "unbound-control",
            "-s",
            str(settings.unbound_control_socket),
            "reload_keep_cache",
        )

    return ConfigTarget(
        name="dns",
        conf_path=settings.unbound_conf_path,
        backup_prefix="zz-sandia.conf",
        service_name=settings.unbound_service_name,
        validator="unbound-checkconf",
        check_args=lambda path: ("unbound-checkconf", str(path)),
        reload=reload,
        tree_check=("unbound-checkconf",),
    )
