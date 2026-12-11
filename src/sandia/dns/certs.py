"""The certificate and key Unbound serves DNS-over-TLS/HTTPS with. They are
written next to the Unbound config (settings.unbound_tls_dir); the key is
readable by the unbound user only through its group."""

from __future__ import annotations

import grp
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ..config import Settings
from ..tls import ensure_self_signed_cert

CERT_NAME = "sandia-dns.pem"
KEY_NAME = "sandia-dns.key"


class CertError(ValueError):
    pass


@dataclass
class CertInfo:
    subject: str
    names: list[str]
    not_after: datetime
    self_signed: bool
    algorithm: str = ""
    fingerprint: str = ""

    @property
    def days_left(self) -> int:
        return (self.not_after - datetime.now(UTC)).days


def cert_paths(settings: Settings) -> tuple[Path, Path]:
    return settings.unbound_tls_dir / CERT_NAME, settings.unbound_tls_dir / KEY_NAME


def read_cert(path: Path) -> CertInfo | None:
    try:
        return parse_cert(path.read_bytes())
    except OSError:
        return None


def parse_cert(pem: bytes) -> CertInfo | None:
    """The details of the first certificate in a PEM, or None if unreadable."""
    try:
        cert = x509.load_pem_x509_certificate(pem)
    except ValueError:
        return None
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        dns_names = [str(n) for n in san.get_values_for_type(x509.DNSName)] + [
            str(n) for n in san.get_values_for_type(x509.IPAddress)
        ]
    except x509.ExtensionNotFound:
        dns_names = []
    public = cert.public_key()
    algorithm = (
        f"ECDSA {public.curve.name}" if isinstance(public, ec.EllipticCurvePublicKey) else type(public).__name__
    )
    return CertInfo(
        cert.subject.rfc4514_string(),
        dns_names,
        cert.not_valid_after_utc,
        cert.issuer == cert.subject,
        f"{algorithm}, {cert.signature_hash_algorithm.name.upper() if cert.signature_hash_algorithm else '?'}",
        cert.fingerprint(hashes.SHA256()).hex(":").upper(),
    )


def _install(settings: Settings, cert_pem: bytes, key_pem: bytes) -> tuple[Path, Path]:
    cert_path, key_path = cert_paths(settings)
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    cert_path.write_bytes(cert_pem)
    cert_path.chmod(0o644)
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key_pem)
    try:
        os.chown(key_path, 0, grp.getgrnam("unbound").gr_gid)
        key_path.chmod(0o640)
    except (KeyError, PermissionError):
        pass  # no unbound group (dummy mode, tests): the key stays private to Sandia
    return cert_path, key_path


def generate_self_signed(
    settings: Settings, extra_names: tuple[str, ...] = (), force: bool = False
) -> tuple[Path, Path]:
    """A self-signed ECDSA P-384 certificate and key, installed for Unbound."""
    source_cert, source_key = ensure_self_signed_cert(
        settings.data_dir / "dns-tls", extra_names, force
    )
    return _install(settings, source_cert.read_bytes(), source_key.read_bytes())


def read_pem(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def install_uploaded(
    settings: Settings, cert_pem: bytes, key_pem: bytes
) -> tuple[Path, Path]:
    """Checks that the pair is a readable certificate and a matching private
    key before writing anything."""
    try:
        cert = x509.load_pem_x509_certificate(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
    except (ValueError, TypeError) as exc:
        raise CertError(
            f"cannot read the certificate or an unencrypted private key: {exc}"
        ) from exc
    public = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if cert.public_key().public_bytes(*public) != key.public_key().public_bytes(
        *public
    ):
        raise CertError("the private key does not belong to the certificate")
    return _install(settings, cert_pem, key_pem)
