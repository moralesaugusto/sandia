import argparse
import asyncio
import hashlib
import os
import secrets
import ssl
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, oui_cache
from .config import Settings
from .csrf import csrf_input, template_csrf_token, verify_csrf
from .db import create_db_engine
from .dhcpd.apply import dir_problem
from .dhcpd.backend import get_backend
from .dns.leasesync import sync_forever
from .dns.lists import refresh_forever
from .dns.querydb import ingest_forever
from .dns.services import update_forever
from .dns.stats import sample_forever
from .dummy_data import seed_dummy_data, seed_dummy_dns
from .errors import register_exception_handlers
from .http_redirect import start_redirect_server
from .i18n import LanguageMiddleware, template_gettext
from .ip_map import MAX_CELLS
from .leases import lease_time_display
from .letsencrypt import renew_forever, startup_pair, verify_gui_after_start
from .models import User
from .routers import (
    about,
    advanced_options,
    ai,
    audit_router,
    auth,
    backups,
    certificates,
    dashboard,
    devices,
    diagnostics,
    dns,
    global_settings,
    interfaces,
    leases_router,
    raw_config,
    reservations,
    review,
    search,
    service,
    subnets,
    users,
)
from .routers.dns import _load as load_dns_config
from .security import hash_password
from .utilization import utilization_color
from .vendors import configure as configure_vendors
from .vendors import lookup_vendor

BASE_DIR = Path(__file__).parent


def _load_or_create_session_secret(settings: Settings) -> str:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    path = settings.session_secret_path
    if path.exists():
        return path.read_text().strip()
    secret = secrets.token_urlsafe(32)
    path.write_text(secret)
    path.chmod(0o600)
    return secret


def _bootstrap_admin(engine, settings: Settings) -> None:
    with Session(engine) as session:
        if session.exec(select(User)).first() is not None:
            return
        if settings.dummy_data:
            # Dummy mode serves synthetic data only, so a well-known login is fine there.
            password = "admin"
        else:
            password = secrets.token_urlsafe(16)
            fd = os.open(settings.initial_password_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(password + "\n")
        session.add(User(username="admin", password_hash=hash_password(password), role="admin"))
        session.commit()
    if settings.dummy_data:
        print("Created initial admin user for dummy mode: admin / admin")
    else:
        print(f"Created initial admin user 'admin' with a random password: {password}", flush=True)
        print(f"It is also saved in {settings.initial_password_path} (mode 0600).")
        print("Change it after logging in, then delete that file.", flush=True)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    if settings.dummy_data:
        seed_dummy_data(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Without the full IEEE registry only about a hundred vendors are known,
        # so fetch it once in the background. About > Update OUI database refreshes it.
        if not settings.dummy_data and not oui_cache.status(settings.data_dir).cached:
            oui_cache.start_refresh(settings.data_dir)
        # Unbound keeps only running totals; this builds the history graph.
        # The same task list runs the scheduled blocklist updates.
        background = (
            [
                asyncio.create_task(sample_forever(settings, app.state.engine)),
                asyncio.create_task(refresh_forever(settings)),
                asyncio.create_task(sync_forever(settings)),
                asyncio.create_task(update_forever(settings, app.state.engine)),
                asyncio.create_task(ingest_forever(settings)),
            ]
            if settings.dns_enabled and not settings.dummy_data
            else []
        )
        # Let's Encrypt is optional: both tasks end at once when it is not configured.
        background += [
            asyncio.create_task(renew_forever(settings, app.state.engine, load_dns_config)),
            asyncio.create_task(verify_gui_after_start(settings)),
        ]
        yield
        for task in background:
            task.cancel()

    app = FastAPI(title="Sandia", version=__version__, dependencies=[Depends(verify_csrf)], lifespan=lifespan)
    register_exception_handlers(app)
    app.state.settings = settings
    app.state.engine = create_db_engine(settings)
    configure_vendors(settings.data_dir)
    if settings.dummy_data and settings.dns_enabled:
        seed_dummy_dns(settings, app.state.engine)
    app.state.templates = Jinja2Templates(directory=BASE_DIR / "templates")
    app.state.templates.env.globals["app_version"] = __version__
    # From the file's content, not the version: a git pull on beta keeps the
    # version but changes the CSS, and browsers would keep the old one.
    app.state.templates.env.globals["css_version"] = hashlib.sha256((BASE_DIR / "static" / "app.css").read_bytes()).hexdigest()[:12]
    app.state.templates.env.globals["utilization_color"] = utilization_color
    app.state.templates.env.globals["max_cells"] = MAX_CELLS
    app.state.templates.env.filters["vendor"] = lookup_vendor
    app.state.templates.env.filters["lease_time"] = lease_time_display
    app.state.templates.env.globals["oui_cached"] = lambda: oui_cache.status(settings.data_dir).cached
    app.state.templates.env.globals["_"] = template_gettext
    app.state.templates.env.globals["csrf_input"] = csrf_input
    app.state.templates.env.globals["csrf_token"] = template_csrf_token
    app.state.templates.env.globals["dhcp_backend"] = get_backend(settings)

    _bootstrap_admin(app.state.engine, settings)

    # Added first so it runs inside SessionMiddleware (the last added is outermost).
    app.add_middleware(LanguageMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=_load_or_create_session_secret(settings),
        session_cookie="sandia_session",
        same_site="lax",
        https_only=settings.enable_https,
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(devices.router)
    app.include_router(global_settings.router)
    app.include_router(subnets.router)
    app.include_router(reservations.router)
    app.include_router(leases_router.router)
    app.include_router(raw_config.router)
    app.include_router(review.router)
    app.include_router(service.router)
    app.include_router(backups.router)
    app.include_router(users.router)
    app.include_router(audit_router.router)
    app.include_router(about.router)
    app.include_router(search.router)
    app.include_router(interfaces.router)
    app.include_router(diagnostics.router)
    app.include_router(ai.router)
    app.include_router(advanced_options.router)
    app.include_router(certificates.router)
    app.include_router(dns.router)

    return app


def _explain_permission_error(exc: PermissionError) -> str:
    return (
        f"\nPermission denied: {exc.filename}\n\n"
        "The default paths this app uses (/var/lib/sandia, /etc/kea/kea-dhcp4.conf,\n"
        "/var/backups/sandia, ...) need root to write. Pick one:\n\n"
        "  1. Try it with no special access at all, using synthetic data:\n"
        "       sandia --dummy\n\n"
        "  2. Point it at somewhere you can write, e.g.:\n"
        "       SANDIA_DATA_DIR=$HOME/.local/share/sandia sandia\n\n"
        "  3. Run it with sudo to manage the real Kea config and service:\n"
        "       sudo .venv/bin/sandia\n\n"
        "See INSTRUCTIONS.md for details."
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandia", description="Web UI for managing a Kea DHCPv4 server.")
    parser.add_argument(
        "--dummy",
        action="store_true",
        help="Run with synthetic demo data instead of a real DHCP config and lease file - no root or sudo required. Testing only.",
    )
    parser.add_argument(
        "--set-password",
        metavar="USERNAME",
        help="Set an existing user's password (prompts for it) and exit, without starting the server. "
        "Useful to change or recover the admin password by editing the database directly.",
    )
    parser.add_argument(
        "--install-service",
        action="store_true",
        help="Install, enable and start a systemd service (sandia.service) so Sandia starts at boot, then exit. Needs root.",
    )
    parser.add_argument("--version", action="version", version=f"sandia {__version__}")
    return parser


SERVICE_UNIT = Path("/etc/systemd/system/sandia.service")


def _service_unit_text(executable: Path) -> str:
    return f"""[Unit]
Description=Sandia web console for Kea DHCPv4
After=network-online.target kea-dhcp4-server.service
Wants=network-online.target

[Service]
ExecStart={executable}
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""


def _install_service(executable: Path, unit_path: Path = SERVICE_UNIT) -> None:
    import subprocess
    import sys

    if os.geteuid() != 0:
        print("--install-service must be run as root.", file=sys.stderr)
        sys.exit(1)
    if not Path("/run/systemd/system").is_dir():
        print("systemd is not running on this machine; cannot install a service.", file=sys.stderr)
        sys.exit(1)
    text = _service_unit_text(executable)
    if unit_path.exists() and unit_path.read_text() != text:
        backup = unit_path.with_name(unit_path.name + ".bak")
        unit_path.replace(backup)
        print(f"{unit_path} already existed and differed; kept the old one as {backup}.")
        print("Settings such as Environment= lines are not carried over; re-add them with: systemctl edit sandia")
    unit_path.write_text(text)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "sandia.service"], check=True)
    print(f"Installed {unit_path}; Sandia now starts at boot. Logs: journalctl -u sandia")


def post_quantum_tls_available() -> bool:
    """OpenSSL 3.5 added the hybrid X25519MLKEM768 key exchange that browsers offer by default."""
    return ssl.OPENSSL_VERSION_INFO >= (3, 5)


def _run_set_password(username: str, settings: Settings) -> None:
    import getpass
    import sys

    try:
        engine = create_db_engine(settings)
    except PermissionError as exc:
        print(_explain_permission_error(exc), file=sys.stderr)
        sys.exit(1)

    with Session(engine) as session:
        user = session.exec(select(User).where(User.username == username)).first()
        if user is None:
            print(f"No such user: {username!r}", file=sys.stderr)
            sys.exit(1)

        password = getpass.getpass("New password: ")
        confirm = getpass.getpass("Confirm password: ")
        if not password:
            print("Password cannot be empty.", file=sys.stderr)
            sys.exit(1)
        if password != confirm:
            print("Passwords did not match.", file=sys.stderr)
            sys.exit(1)

        user.password_hash = hash_password(password)
        session.add(user)
        session.commit()

    print(f"Password updated for {username!r}.")


def run(argv: list[str] | None = None) -> None:
    import sys

    import uvicorn

    args = _build_arg_parser().parse_args(argv)
    if args.dummy:
        os.environ["SANDIA_DUMMY_DATA"] = "1"

    if args.install_service:
        _install_service(Path(sys.argv[0]).absolute())
        return

    settings = Settings()

    if args.set_password:
        _run_set_password(args.set_password, settings)
        return

    try:
        app = create_app(settings)
    except PermissionError as exc:
        print(_explain_permission_error(exc), file=sys.stderr)
        sys.exit(1)

    if settings.dummy_data:
        print(f"Dummy data mode (--dummy / SANDIA_DUMMY_DATA=1) - using synthetic config at {settings.dhcpd_conf_path}")

    ssl_kwargs = {}
    if settings.enable_https:
        try:
            cert_path, key_path = startup_pair(settings)
        except PermissionError as exc:
            print(_explain_permission_error(exc), file=sys.stderr)
            sys.exit(1)
        ssl_kwargs = {"ssl_certfile": str(cert_path), "ssl_keyfile": str(key_path)}
        print(f"HTTPS enabled - serving on https://{settings.host}:{settings.port}")
    else:
        print(f"HTTPS disabled (SANDIA_HTTPS=0) - serving on http://{settings.host}:{settings.port}")
        if settings.host not in ("127.0.0.1", "::1", "localhost"):
            print("SECURITY WARNING: plain HTTP on a non-loopback address sends passwords and session")
            print("cookies unencrypted. Use HTTPS, or bind to 127.0.0.1 behind a TLS reverse proxy.")

    if problem := dir_problem(settings, settings.staging_dir):
        print(f"WARNING: config changes will fail - {problem}", file=sys.stderr, flush=True)

    if settings.enable_https and not post_quantum_tls_available():
        print(
            f"WARNING: {ssl.OPENSSL_VERSION} has no post-quantum key exchange (needs OpenSSL 3.5+); "
            "browsers will fall back to classical key exchange. Use a Python built against OpenSSL 3.5+.",
            file=sys.stderr,
            flush=True,
        )

    if settings.enable_https and settings.http_redirect_port not in (0, settings.port):
        start_redirect_server(settings.host, settings.http_redirect_port, settings.port)
        print(f"Plain HTTP on port {settings.http_redirect_port} redirects to HTTPS (SANDIA_HTTP_REDIRECT_PORT=0 disables)")

    config = uvicorn.Config(app, host=settings.host, port=settings.port, **ssl_kwargs)
    config.load()
    if config.ssl:
        # TLS 1.2 has no post-quantum key exchange, so never allow a downgrade to it.
        config.ssl.minimum_version = ssl.TLSVersion.TLSv1_3
    uvicorn.Server(config).run()
