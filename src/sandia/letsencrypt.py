"""Optional Let's Encrypt certificates for the web interface and for Unbound's
DNS-over-TLS/HTTPS. Nothing here runs until an admin configures it on the
Certificates page, and it needs the external `certbot` command; without it
Sandia keeps its self-signed certificate exactly as before.

Safety rules: a new certificate is checked before anything uses it, the
previous one is kept, the web interface falls back to it if the new pair fails
to load or to answer after the restart, and Unbound's pair is restored if it
does not come back."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from sqlmodel import Session

from .config import Settings
from .dns import certs
from .dns.ctrl import UnboundControlError, run_control
from .models import AuditLog
from .tls import ensure_self_signed_cert

CERT_NAME = "sandia"
METHODS = ("http", "cloudflare", "rfc2136")
RENEW_WHEN_DAYS_LEFT = 30
CHECK_EVERY = 12 * 3600
CERTBOT_TIMEOUT = 600
RFC2136_ALGORITHMS = ("HMAC-SHA256", "HMAC-SHA384", "HMAC-SHA512", "HMAC-SHA224", "HMAC-SHA1", "HMAC-MD5")

_NAME = re.compile(r"^(?:\*\.)?(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$")
_EMAIL = re.compile(r"^[^@\s,;<>\"']+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{20,200}$")
_KEYNAME = re.compile(r"^[A-Za-z0-9._-]{1,128}\.?$")
_SECRET = re.compile(r"^[A-Za-z0-9+/=]{8,512}$")
_HOST = re.compile(r"^[A-Za-z0-9.:-]{1,253}$")


class LetsEncryptError(ValueError):
    pass


@dataclass
class LeConfig:
    names: list[str] = field(default_factory=list)
    method: str = "http"
    email: str = ""
    use_gui: bool = True
    use_dns: bool = True
    last_ok: float = 0
    last_error: str = ""
    last_output: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.names)


def base_dir(settings: Settings) -> Path:
    return settings.data_dir / "letsencrypt"


def _config_path(settings: Settings) -> Path:
    return base_dir(settings) / "config.json"


def load(settings: Settings) -> LeConfig:
    try:
        saved = json.loads(_config_path(settings).read_text())
    except (OSError, ValueError):
        return LeConfig()
    known = {f.name for f in fields(LeConfig)}
    config = LeConfig(**{k: v for k, v in saved.items() if k in known}) if isinstance(saved, dict) else LeConfig()
    if config.method not in METHODS:
        config.method = "http"
    return config


def save(settings: Settings, config: LeConfig) -> None:
    base_dir(settings).mkdir(parents=True, exist_ok=True)
    base_dir(settings).chmod(0o700)
    _config_path(settings).write_text(json.dumps(asdict(config)))


def available(settings: Settings) -> bool:
    return shutil.which(settings.certbot_path) is not None


def parse_names(text: str, method: str) -> list[str]:
    names = list(dict.fromkeys(n.lower() for n in re.split(r"[\s,;]+", text.strip()) if n))
    if not names:
        raise LetsEncryptError("Enter at least one host name, such as dns.example.com.")
    if len(names) > 10:
        raise LetsEncryptError("At most 10 names.")
    for name in names:
        if not _NAME.match(name):
            raise LetsEncryptError(f"{name} is not a valid public host name. Let's Encrypt cannot issue for IP addresses or names without a domain.")
        if name.startswith("*.") and method == "http":
            raise LetsEncryptError("A wildcard name needs the DNS method, not the web method.")
    return names


def parse_email(text: str) -> str:
    text = text.strip()
    if text and not _EMAIL.match(text):
        raise LetsEncryptError("That email address does not look right. It can also be left empty.")
    return text


# credentials ---------------------------------------------------------------

def _credentials_path(settings: Settings, method: str) -> Path:
    return base_dir(settings) / f"{method}.ini"


def has_credentials(settings: Settings, method: str) -> bool:
    return _credentials_path(settings, method).is_file()


def _write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    path.chmod(0o600)


def save_credentials(settings: Settings, method: str, values: dict[str, str]) -> None:
    """Writes the provider's credentials file (mode 0600) if values were given;
    an empty form keeps the file already saved."""
    if method == "cloudflare":
        token = values.get("cloudflare_token", "").strip()
        if not token:
            if not has_credentials(settings, method):
                raise LetsEncryptError("Enter the Cloudflare API token.")
            return
        if not _TOKEN.match(token):
            raise LetsEncryptError("That does not look like a Cloudflare API token (letters, digits, - and _ only).")
        _write_secret(_credentials_path(settings, method), f"dns_cloudflare_api_token = {token}\n")
    elif method == "rfc2136":
        server, keyname, secret = (values.get(k, "").strip() for k in ("rfc2136_server", "rfc2136_keyname", "rfc2136_secret"))
        algorithm = values.get("rfc2136_algorithm", "HMAC-SHA256")
        port = values.get("rfc2136_port", "53").strip() or "53"
        if not (server or keyname or secret):
            if not has_credentials(settings, method):
                raise LetsEncryptError("Enter the DNS server, key name and secret for RFC 2136.")
            return
        if not _HOST.match(server) or not _KEYNAME.match(keyname) or not _SECRET.match(secret):
            raise LetsEncryptError("The RFC 2136 server, key name or secret has characters that are not allowed.")
        if algorithm not in RFC2136_ALGORITHMS or not port.isdigit() or not 0 < int(port) < 65536:
            raise LetsEncryptError("The RFC 2136 algorithm or port is not valid.")
        _write_secret(
            _credentials_path(settings, method),
            f"dns_rfc2136_server = {server}\ndns_rfc2136_port = {port}\ndns_rfc2136_name = {keyname}\n"
            f"dns_rfc2136_secret = {secret}\ndns_rfc2136_algorithm = {algorithm}\n",
        )


# certbot --------------------------------------------------------------------

def _common(settings: Settings) -> list[str]:
    base = base_dir(settings)
    args = [settings.certbot_path, "--non-interactive", "--config-dir", str(base / "certbot"), "--work-dir", str(base / "work"), "--logs-dir", str(base / "logs")]
    if settings.acme_server:
        args += ["--server", settings.acme_server]
    return args


def request_args(settings: Settings, config: LeConfig, dry_run: bool) -> list[str]:
    """The certbot command to get the certificate, as an argument list (never a
    shell string). A dry run asks Let's Encrypt's staging server and stores nothing."""
    args = _common(settings)
    args.insert(1, "certonly")
    args += ["--agree-tos", "--cert-name", CERT_NAME]
    args += ["--email", config.email] if config.email else ["--register-unsafely-without-email"]
    for name in config.names:
        args += ["-d", name]
    if config.method == "http":
        args += ["--standalone", "--preferred-challenges", "http", "--http-01-port", "80"]
    elif config.method == "cloudflare":
        args += ["--dns-cloudflare", "--dns-cloudflare-credentials", str(_credentials_path(settings, "cloudflare"))]
    else:
        args += ["--dns-rfc2136", "--dns-rfc2136-credentials", str(_credentials_path(settings, "rfc2136"))]
    if dry_run:
        args.append("--dry-run")
    return args


def renew_args(settings: Settings) -> list[str]:
    args = _common(settings)
    args.insert(1, "renew")
    return args + ["--cert-name", CERT_NAME, "--no-random-sleep-on-renew"]


async def run_certbot(settings: Settings, args: list[str]) -> tuple[bool, str]:
    env = dict(os.environ)
    if settings.acme_ca:
        env["REQUESTS_CA_BUNDLE"] = settings.acme_ca
    try:
        process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env)
        output, _unused = await asyncio.wait_for(process.communicate(), CERTBOT_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        return False, f"Could not run certbot: {exc}"
    return process.returncode == 0, output.decode(errors="replace")[-3000:]


def live_pair(settings: Settings) -> tuple[bytes, bytes] | None:
    live = base_dir(settings) / "certbot" / "live" / CERT_NAME
    try:
        return (live / "fullchain.pem").read_bytes(), (live / "privkey.pem").read_bytes()
    except OSError:
        return None


# checking and using a certificate ---------------------------------------------

def check_pair(cert_pem: bytes, key_pem: bytes, names: list[str]) -> certs.CertInfo:
    """Refuses a pair that is unreadable, mismatched, expired or missing a requested name."""
    try:
        leaf = x509.load_pem_x509_certificate(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
    except (ValueError, TypeError) as exc:
        raise LetsEncryptError(f"The certificate or key cannot be read: {exc}") from exc
    public = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if leaf.public_key().public_bytes(*public) != key.public_key().public_bytes(*public):
        raise LetsEncryptError("The private key does not belong to the certificate.")
    info = certs.parse_cert(cert_pem)
    if info is None or info.days_left < 0:
        raise LetsEncryptError("The certificate has already expired.")
    missing = [n for n in names if n not in info.names]
    if missing:
        raise LetsEncryptError(f"The certificate does not cover: {', '.join(missing)}")
    return info


def loads_for_serving(cert_path: Path, key_path: Path) -> str | None:
    """None if a TLS server could use this pair, else why not."""
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(str(cert_path), str(key_path))
    except (ssl.SSLError, OSError, ValueError) as exc:
        return str(exc)
    return None


def _handshake(host: str, port: int, name: str, cafile: str) -> str | None:
    context = ssl.create_default_context(cafile=cafile or None)
    try:
        with socket.create_connection((host, port), timeout=8) as plain, context.wrap_socket(plain, server_hostname=name):
            return None
    except (OSError, ssl.SSLError) as exc:
        return str(exc)


async def check_tls(settings: Settings, host: str, port: int, name: str) -> str | None:
    """None if a client that trusts the issuing CA gets a valid handshake for `name`."""
    return await asyncio.to_thread(_handshake, host, port, name, settings.acme_ca)


# web interface -------------------------------------------------------------------

def trusted_dir(settings: Settings) -> Path:
    return settings.tls_dir / "trusted"


def previous_dir(settings: Settings) -> Path:
    return settings.tls_dir / "previous"


def _pair(directory: Path) -> tuple[Path, Path]:
    return directory / "cert.pem", directory / "key.pem"


def _write_pair(directory: Path, cert_pem: bytes, key_pem: bytes) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = _pair(directory)
    cert_path.write_bytes(cert_pem)
    _write_secret(key_path, key_pem.decode())


def has_trusted(settings: Settings) -> bool:
    return all(p.is_file() for p in _pair(trusted_dir(settings)))


def has_previous(settings: Settings) -> bool:
    return any(p.is_file() for p in _pair(previous_dir(settings))) or has_trusted(settings)


def deploy_gui(settings: Settings, cert_pem: bytes, key_pem: bytes, name: str) -> None:
    """Keeps what the web interface uses now as "previous", installs the new pair
    and leaves a note for the start-up check."""
    if has_trusted(settings):
        shutil.rmtree(previous_dir(settings), ignore_errors=True)
        shutil.copytree(trusted_dir(settings), previous_dir(settings))
    else:
        shutil.rmtree(previous_dir(settings), ignore_errors=True)  # the self-signed pair is the way back
    _write_pair(trusted_dir(settings), cert_pem, key_pem)
    _write_secret(base_dir(settings) / "verify-gui.json", json.dumps({"name": name, "at": time.time()}))


def revert_gui(settings: Settings) -> bool:
    """Back to the previous trusted pair (True) or to the self-signed one (False)."""
    shutil.rmtree(trusted_dir(settings), ignore_errors=True)
    if any(p.is_file() for p in _pair(previous_dir(settings))):
        shutil.move(str(previous_dir(settings)), str(trusted_dir(settings)))
        return True
    return False


def startup_pair(settings: Settings) -> tuple[Path, Path]:
    """The pair the web interface starts with: the trusted one if it loads, then
    the previous one, then the self-signed one Sandia always had."""
    for directory in (trusted_dir(settings), previous_dir(settings)):
        cert_path, key_path = _pair(directory)
        if cert_path.is_file() and key_path.is_file():
            problem = loads_for_serving(cert_path, key_path)
            if problem is None:
                return cert_path, key_path
            config = load(settings)
            config.last_error = f"The saved certificate in {directory.name} could not be loaded ({problem}); a different one is in use."
            save(settings, config)
    return ensure_self_signed_cert(settings.tls_dir)


def schedule_restart(settings: Settings) -> bool:
    """Restarts Sandia in a few seconds when it runs under systemd. False means
    the person has to restart it."""
    if settings.dummy_data or not os.environ.get("INVOCATION_ID") or not shutil.which("systemd-run"):
        return False
    try:
        subprocess.Popen(
            ["systemd-run", "--on-active=3", "--collect", "systemctl", "restart", "sandia.service"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    return True


async def verify_gui_after_start(settings: Settings) -> None:
    """Once the server is up on a certificate that was just deployed, connect to it
    like a client would. If that fails, go back to the previous certificate."""
    marker = base_dir(settings) / "verify-gui.json"
    if not marker.is_file() or not settings.enable_https or settings.dummy_data:
        return
    try:
        name = json.loads(marker.read_text())["name"]
    except (OSError, ValueError, KeyError):
        marker.unlink(missing_ok=True)
        return
    await asyncio.sleep(4)  # the server starts listening after the startup tasks are launched
    marker.unlink(missing_ok=True)  # one try only, so a failure can never loop
    problem = await check_tls(settings, "127.0.0.1", settings.port, name)
    config = load(settings)
    if problem is None:
        config.last_ok, config.last_error = time.time(), ""
        save(settings, config)
        return
    went_to = "the previous certificate" if revert_gui(settings) else "the self-signed certificate"
    config.last_error = f"The new certificate did not work for {name} ({problem}). Sandia went back to {went_to}."
    save(settings, config)
    schedule_restart(settings)


# Unbound ---------------------------------------------------------------------------

def _dns_previous(settings: Settings) -> tuple[Path, Path]:
    return _pair(base_dir(settings) / "dns-previous")


def deploy_dns_files(settings: Settings, cert_pem: bytes, key_pem: bytes) -> tuple[Path, Path]:
    cert_path, key_path = certs.cert_paths(settings)
    if cert_path.is_file() and key_path.is_file():
        _write_pair(base_dir(settings) / "dns-previous", cert_path.read_bytes(), key_path.read_bytes())
    return certs.install_uploaded(settings, cert_pem, key_pem)


def restore_dns_files(settings: Settings) -> bool:
    cert_path, key_path = _dns_previous(settings)
    if not (cert_path.is_file() and key_path.is_file()):
        return False
    certs.install_uploaded(settings, cert_path.read_bytes(), key_path.read_bytes())
    return True


async def activate_dns(settings: Settings, dot_enabled: bool, name: str) -> str | None:
    """Makes Unbound read the replaced files and checks DNS-over-TLS answers with
    the new certificate. On failure the previous files are put back. None means fine."""
    problem = None
    try:
        await run_control(settings, "reload_keep_cache")
        if dot_enabled and not settings.dummy_data:
            await asyncio.sleep(2)
            problem = await check_tls(settings, "127.0.0.1", 853, name)
    except (UnboundControlError, OSError) as exc:
        problem = str(exc)
    if problem is None:
        return None
    if restore_dns_files(settings):
        try:
            await run_control(settings, "reload_keep_cache")
        except (UnboundControlError, OSError):
            pass
    return problem


# renewal -------------------------------------------------------------------------------

def current_info(settings: Settings) -> certs.CertInfo | None:
    pair = live_pair(settings)
    return certs.parse_cert(pair[0]) if pair else None


def _audit(engine, action: str, detail: str, success: bool) -> None:
    with Session(engine) as session:
        session.add(AuditLog(username="system", action=action, detail=detail[:500], success=success, ip_address="local"))
        session.commit()


async def renew_if_due(settings: Settings, engine, dns_config_loader) -> None:
    config = load(settings)
    if not config.configured or not available(settings):
        return
    info = current_info(settings)
    if info is None or info.days_left > RENEW_WHEN_DAYS_LEFT:
        return
    ok, output = await run_certbot(settings, renew_args(settings))
    config.last_output = output
    pair = live_pair(settings)
    if not ok or pair is None:
        config.last_error = "The renewal failed. The current certificate stays in use."
        save(settings, config)
        _audit(engine, "letsencrypt_renew", "renewal failed", False)
        return
    try:
        check_pair(*pair, config.names)
    except LetsEncryptError as exc:
        config.last_error = f"The renewed certificate was refused: {exc}"
        save(settings, config)
        _audit(engine, "letsencrypt_renew", config.last_error, False)
        return
    problems = []
    if config.use_dns and settings.dns_enabled:
        dns = dns_config_loader(settings)
        deploy_dns_files(settings, *pair)
        problem = await activate_dns(settings, dns.dot, config.names[0])
        if problem:
            problems.append(f"Unbound: {problem}; its previous certificate was restored")
    if config.use_gui and settings.enable_https:
        deploy_gui(settings, *pair, config.names[0])
        schedule_restart(settings)
    config.last_error = "; ".join(problems)
    config.last_ok = 0 if problems else time.time()
    save(settings, config)
    _audit(engine, "letsencrypt_renew", config.last_error or "renewed", not problems)


async def renew_forever(settings: Settings, engine, dns_config_loader) -> None:
    await asyncio.sleep(300)
    while True:
        try:
            await renew_if_due(settings, engine, dns_config_loader)
        except (OSError, ValueError, UnboundControlError) as exc:  # the loop must keep running; the cause is on the Certificates page
            config = load(settings)
            config.last_error = f"The renewal check failed: {exc}"
            save(settings, config)
        await asyncio.sleep(CHECK_EVERY)


# preflight --------------------------------------------------------------------------------

def port_80_free() -> bool:
    try:
        with socket.socket() as probe:
            probe.bind(("", 80))
    except OSError:
        return False
    return True


def preflight(settings: Settings, config: LeConfig) -> list[tuple[str, str]]:
    """(level, text) findings: "bad" stops the request, "warn" is advice, "ok" is fine."""
    findings = []
    if not available(settings):
        return [("bad", "certbot is not installed. Run ./install.sh --letsencrypt, or: apt install certbot python3-certbot-dns-cloudflare python3-certbot-dns-rfc2136")]
    findings.append(("ok", "certbot is installed."))
    private = []
    for name in config.names:
        if name.startswith("*."):
            continue
        try:
            addresses = {i[4][0] for i in socket.getaddrinfo(name, None)}
        except OSError:
            findings.append(("warn", f"{name} does not resolve from this machine. Let's Encrypt needs a public DNS record for it."))
            continue
        private += [a for a in addresses if ipaddress.ip_address(a).is_private]
        findings.append(("ok", f"{name} resolves to {', '.join(sorted(addresses))}."))
    if config.method == "http":
        if not port_80_free():
            findings.append(("bad", "Port 80 is in use or cannot be opened. The web method needs it free for a few seconds."))
        else:
            findings.append(("ok", "Port 80 is free here. It must also be reachable from the internet."))
        if private:
            findings.append(("warn", "The name points to a private address. Let's Encrypt cannot reach it, so use the DNS method."))
    elif not has_credentials(settings, config.method):
        findings.append(("bad", "The DNS provider details are missing."))
    return findings
