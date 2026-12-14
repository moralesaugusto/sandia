import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Request

# Per-backend defaults for the settings whose sensible value depends on which
# DHCP server is managed; an explicit env var or constructor arg always wins.
# Kea values match Debian's kea-dhcp4-server package (systemd unit, AppArmor
# profile). Its packaged config logs to stdout, so the Kea log source
# defaults to the systemd journal (see diagnostics/dhcp_log.py).
_BACKEND_DEFAULTS = {
    "isc": {
        "dhcpd_conf_path": ("DHCPD_CONF_PATH", "/etc/dhcp/dhcpd.conf"),
        "leases_path": ("DHCPD_LEASES_PATH", "/var/lib/dhcp/dhcpd.leases"),
        "dhcp_log_path": ("SANDIA_DHCP_LOG_PATH", "/var/log/syslog"),
        "service_name": ("SANDIA_SERVICE_NAME", "isc-dhcp-server"),
    },
    "kea": {
        "dhcpd_conf_path": ("DHCPD_CONF_PATH", "/etc/kea/kea-dhcp4.conf"),
        "leases_path": ("DHCPD_LEASES_PATH", "/var/lib/kea/kea-leases4.csv"),
        "dhcp_log_path": ("SANDIA_DHCP_LOG_PATH", "journal"),
        "service_name": ("SANDIA_SERVICE_NAME", "kea-dhcp4-server"),
    },
}


# SANDIA_DHCP_LOG_PATH value meaning "read the service's systemd journal".
JOURNAL = Path("journal")
# Unbound's own log file, written when query logging is on (dns/config_file.py).
# Under /var/lib/unbound because Unbound's AppArmor profile lets it write there.
UNBOUND_LOG_FILE = "/var/lib/unbound/unbound.log"


@dataclass
class Settings:
    # data_dir has no default_factory: its default depends on dummy_data,
    # which is itself a field, so it's resolved once in __post_init__ where
    # every field's final value (env var or explicit constructor arg) is
    # already known - that keeps the "dummy mode needs no special access"
    # guarantee consistent regardless of how Settings was constructed.
    data_dir: Path | None = None
    # These and service_name default per backend (see _BACKEND_DEFAULTS), resolved in
    # __post_init__ for the same reason as data_dir.
    dhcpd_conf_path: Path | None = None
    leases_path: Path | None = None
    dhcp_log_path: Path | None = None
    interfaces_conf_path: Path = field(
        default_factory=lambda: Path(os.environ.get("SANDIA_INTERFACES_CONF", "/etc/default/isc-dhcp-server"))
    )
    backup_dir: Path = field(default_factory=lambda: Path(os.environ.get("SANDIA_BACKUP_DIR", "/var/backups/sandia")))
    service_name: str | None = None
    # None resolves in __post_init__: all interfaces with HTTPS, loopback only with plain HTTP.
    host: str | None = field(default_factory=lambda: os.environ.get("SANDIA_HOST"))
    port: int = field(default_factory=lambda: int(os.environ.get("SANDIA_PORT", "7001")))
    # Plain-HTTP listener that redirects to HTTPS (0 disables it).
    http_redirect_port: int = field(default_factory=lambda: int(os.environ.get("SANDIA_HTTP_REDIRECT_PORT", "7000")))
    enable_https: bool = field(default_factory=lambda: os.environ.get("SANDIA_HTTPS", "1") != "0")
    dummy_data: bool = field(default_factory=lambda: os.environ.get("SANDIA_DUMMY_DATA", "0") != "0")
    kea_control_socket: Path = field(
        default_factory=lambda: Path(os.environ.get("SANDIA_KEA_CONTROL_SOCKET", "/run/kea/kea4-ctrl-socket"))
    )
    # "kea" (default, supported) or "isc" (legacy); see dhcpd/backend.py.
    dhcp_backend: str = field(default_factory=lambda: os.environ.get("SANDIA_DHCP_BACKEND", "kea"))
    # SANDIA_DHCP: "auto" (on when the DHCP server binary or its config file
    # exists), "1" or "0". Lets a DNS-only install hide the DHCP pages.
    dhcp_mode: str = field(default_factory=lambda: os.environ.get("SANDIA_DHCP", "auto"))
    # Unbound DNS (see dns/). The managed file is a drop-in that sorts after
    # Debian's own files in unbound.conf.d, so its settings win.
    # SANDIA_DNS: "auto" (on when `unbound` is installed), "1" or "0".
    dns_enabled: bool | None = None
    unbound_conf_path: Path = field(
        default_factory=lambda: Path(os.environ.get("SANDIA_UNBOUND_CONF", "/etc/unbound/unbound.conf.d/zz-sandia.conf"))
    )
    unbound_service_name: str = field(default_factory=lambda: os.environ.get("SANDIA_UNBOUND_SERVICE", "unbound"))
    unbound_control_socket: Path = field(default_factory=lambda: Path(os.environ.get("SANDIA_UNBOUND_CONTROL_SOCKET", "/run/unbound.ctl")))
    # Unbound's log file, read into the query database (dns/querydb.py).
    dns_log_path: Path = field(default_factory=lambda: Path(os.environ.get("SANDIA_DNS_LOG_PATH", UNBOUND_LOG_FILE)))
    # Where the DNS-over-TLS/HTTPS certificate and key are written; Unbound's
    # AppArmor profile allows reading /etc/unbound/**.
    unbound_tls_dir: Path = field(default_factory=lambda: Path(os.environ.get("SANDIA_UNBOUND_TLS_DIR", "/etc/unbound")))
    # Where the blocklist zone files Sandia generates are written; Unbound's
    # AppArmor profile allows reading and writing /var/lib/unbound.
    unbound_rpz_dir: Path = field(default_factory=lambda: Path(os.environ.get("SANDIA_UNBOUND_RPZ_DIR", "/var/lib/unbound")))

    @property
    def dhcp_enabled(self) -> bool:
        if self.dhcp_mode != "auto":
            return self.dhcp_mode != "0"
        binary = "kea-dhcp4" if self.dhcp_backend == "kea" else "dhcpd"
        return self.dummy_data or shutil.which(binary) is not None or Path(self.dhcpd_conf_path).exists()

    def __post_init__(self) -> None:
        if self.dhcp_backend not in _BACKEND_DEFAULTS:
            raise ValueError(f"SANDIA_DHCP_BACKEND must be one of {', '.join(_BACKEND_DEFAULTS)}, got {self.dhcp_backend!r}")
        for name, (env_var, default) in _BACKEND_DEFAULTS[self.dhcp_backend].items():
            if getattr(self, name) is None:
                value = os.environ.get(env_var, default)
                setattr(self, name, value if name == "service_name" else Path(value))

        if self.dns_enabled is None:
            mode = os.environ.get("SANDIA_DNS", "auto")
            self.dns_enabled = (self.dummy_data or shutil.which("unbound") is not None) if mode == "auto" else mode != "0"

        if self.host is None:
            self.host = "0.0.0.0" if self.enable_https else "127.0.0.1"

        if self.data_dir is None:
            if "SANDIA_DATA_DIR" in os.environ:
                self.data_dir = Path(os.environ["SANDIA_DATA_DIR"])
            elif self.dummy_data:
                # Dummy mode promises to need no special access -
                # /var/lib/sandia requires root/a provisioned service
                # account, so fall back to a per-user location that works
                # no matter how dummy_data ended up True (env var, --dummy,
                # or a direct Settings(dummy_data=True) construction).
                self.data_dir = Path.home() / ".local" / "share" / "sandia-dummy"
            else:
                self.data_dir = Path("/var/lib/sandia")

        if self.dummy_data:
            # Testing-only mode: never touch real system paths, regardless
            # of DHCPD_CONF_PATH/DHCPD_LEASES_PATH - always use a sandboxed
            # location under the data dir.
            dummy = self.data_dir / "dummy"
            if self.dhcp_backend == "kea":
                self.dhcpd_conf_path = dummy / "kea-dhcp4.conf"
                self.leases_path = dummy / "kea-leases4.csv"
                self.dhcp_log_path = dummy / "kea-dhcp4.log"
            else:
                self.dhcpd_conf_path = dummy / "dhcpd.conf"
                self.leases_path = dummy / "dhcpd.leases"
                self.dhcp_log_path = dummy / "dhcpd.log"
            self.backup_dir = dummy / "backups"
            self.unbound_conf_path = dummy / "unbound" / "zz-sandia.conf"
            self.dns_log_path = dummy / "unbound" / "unbound.log"
            self.unbound_tls_dir = dummy / "unbound"
            self.unbound_rpz_dir = dummy / "unbound"
            self.interfaces_conf_path = dummy / "isc-dhcp-server-defaults"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "sandia.db"

    @property
    def staging_dir(self) -> Path:
        # Where proposed configs are staged for validation. Deliberately
        # colocated with dhcpd_conf_path (typically /etc/dhcp/),
        # not under data_dir: the isc-dhcp-server AppArmor profile Debian/
        # Ubuntu ship (/etc/apparmor.d/usr.sbin.dhcpd) grants dhcpd read
        # access to /etc/dhcp/** but nothing under /var/lib/sandia/. Staging
        # there made `dhcpd -t` fail with a permission error - enforced by
        # AppArmor's mandatory access control, which root does not bypass -
        # even when Sandia itself runs as root.
        return self.dhcpd_conf_path.parent

    @property
    def dns_dummy_stats_path(self) -> Path:
        return self.unbound_conf_path.parent / "stats.txt"

    # Let's Encrypt is optional: it needs the `certbot` command, found on PATH or here.
    certbot_path: str = field(default_factory=lambda: os.environ.get("SANDIA_CERTBOT", "certbot"))
    # Only for testing against another ACME server (such as Pebble) and its CA file.
    acme_server: str = field(default_factory=lambda: os.environ.get("SANDIA_ACME_SERVER", ""))
    acme_ca: str = field(default_factory=lambda: os.environ.get("SANDIA_ACME_CA", ""))

    @property
    def initial_password_path(self) -> Path:
        return self.data_dir / "initial-admin-password"

    @property
    def tls_dir(self) -> Path:
        return self.data_dir / "tls"

    @property
    def session_secret_path(self) -> Path:
        return self.data_dir / "session-secret"


def get_settings(request: Request) -> "Settings":
    return request.app.state.settings
