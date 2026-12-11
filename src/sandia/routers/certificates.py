import shutil
import socket
import time

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlmodel import Session

from .. import letsencrypt as le
from ..audit import log_action
from ..config import Settings, get_settings
from ..db import get_session
from ..dns import certs
from ..i18n import _
from ..models import User
from ..rendering import set_flash
from ..security import require_role
from .dns import _load as load_dns_config
from .dns import _propose as propose_dns

router = APIRouter()
PAGE = "/settings/certificates"
BACK = "/settings#certificates"  # the Certificates section of the General page


def page_context(settings: Settings) -> dict:
    """What the Certificates section of the General page shows."""
    config = le.load(settings)
    gui_path = le.trusted_dir(settings) / "cert.pem" if le.has_trusted(settings) else settings.tls_dir / "cert.pem"
    dns_cert, _key = certs.cert_paths(settings)
    dns_config = load_dns_config(settings) if settings.dns_enabled else None
    return {
        "config": config,
        "available": le.available(settings),
        "gui_cert": certs.read_cert(gui_path),
        "gui_trusted": le.has_trusted(settings),
        "dns_cert": certs.read_cert(dns_cert) if settings.dns_enabled else None,
        "dns_uses_it": bool(dns_config and dns_config.tls_cert == str(dns_cert)),
        "can_go_back": le.has_previous(settings),
        "https": settings.enable_https,
        "default_name": socket.getfqdn(),
        "methods": le.METHODS,
        "algorithms": le.RFC2136_ALGORITHMS,
        "saved": {m: le.has_credentials(settings, m) for m in le.METHODS},
        "findings": le.preflight(settings, config) if config.configured else [],
        "renew_days": le.RENEW_WHEN_DAYS_LEFT,
    }


@router.get(PAGE)
async def certificates_page(user: User = Depends(require_role("admin"))):
    """The page moved into General; this keeps old links working."""
    return RedirectResponse(BACK, status_code=303)


def _read_form(settings: Settings, form: dict) -> le.LeConfig:
    """Checks the Certificates form and saves it (and the provider secrets)."""
    config = le.load(settings)
    method = form.get("method", "http")
    if method not in le.METHODS:
        raise le.LetsEncryptError(_("Choose how Let's Encrypt should check the name."))
    config.method = method
    config.names = le.parse_names(form.get("names", ""), method)
    config.email = le.parse_email(form.get("email", ""))
    config.use_gui = form.get("use_gui") == "on"
    config.use_dns = form.get("use_dns") == "on"
    if method != "http":
        le.save_credentials(settings, method, form)
    le.save(settings, config)
    return config


async def _submitted(request: Request) -> dict:
    return {key: str(value) for key, value in (await request.form()).items()}


@router.post(PAGE + "/check")
async def check(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """A dry run on Let's Encrypt's staging server: nothing is stored or deployed."""
    try:
        config = _read_form(settings, await _submitted(request))
    except le.LetsEncryptError as exc:
        set_flash(request, str(exc), kind="error")
        return RedirectResponse(BACK, status_code=303)
    if any(level == "bad" for level, _text in le.preflight(settings, config)):
        set_flash(request, _("Fix the items marked in red first."), kind="error")
        return RedirectResponse(BACK, status_code=303)
    ok, output = await le.run_certbot(settings, le.request_args(settings, config, dry_run=True))
    config.last_output = output
    config.last_error = "" if ok else _("The test failed. The details are below.")
    le.save(settings, config)
    log_action(session, request, user, "letsencrypt_test", ", ".join(config.names), success=ok)
    set_flash(request, _("The test passed. Let's Encrypt can issue a certificate for these names.") if ok else config.last_error, kind="success" if ok else "error")
    return RedirectResponse(BACK, status_code=303)


@router.post(PAGE + "/issue")
async def issue(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    try:
        config = _read_form(settings, await _submitted(request))
    except le.LetsEncryptError as exc:
        set_flash(request, str(exc), kind="error")
        return RedirectResponse(BACK, status_code=303)
    if not (config.use_gui or config.use_dns):
        set_flash(request, _("Choose where to use the certificate."), kind="error")
        return RedirectResponse(BACK, status_code=303)
    if any(level == "bad" for level, _text in le.preflight(settings, config)):
        set_flash(request, _("Fix the items marked in red first."), kind="error")
        return RedirectResponse(BACK, status_code=303)

    ok, output = await le.run_certbot(settings, le.request_args(settings, config, dry_run=False))
    config.last_output = output
    pair = le.live_pair(settings) if ok else None
    if pair is None:
        config.last_error = _("Let's Encrypt did not issue the certificate. The details are below. Nothing was changed.")
        le.save(settings, config)
        log_action(session, request, user, "letsencrypt_issue", ", ".join(config.names), success=False)
        set_flash(request, config.last_error, kind="error")
        return RedirectResponse(BACK, status_code=303)
    try:
        le.check_pair(*pair, config.names)
    except le.LetsEncryptError as exc:
        config.last_error = _("The certificate was refused: {error}. Nothing was changed.", error=str(exc))
        le.save(settings, config)
        log_action(session, request, user, "letsencrypt_issue", config.last_error, success=False)
        set_flash(request, config.last_error, kind="error")
        return RedirectResponse(BACK, status_code=303)

    config.last_error = ""
    messages = []
    review = None
    if config.use_dns and settings.dns_enabled:
        dns_config = load_dns_config(settings)
        cert_path, key_path = le.deploy_dns_files(settings, *pair)
        problem = await le.activate_dns(settings, dns_config.dot, config.names[0])
        if problem:
            config.last_error = _("Unbound did not accept the certificate ({error}); its previous certificate was restored.", error=problem)
        elif dns_config.tls_cert != str(cert_path):
            dns_config.tls_cert, dns_config.tls_key = str(cert_path), str(key_path)
            review = dns_config  # Unbound's config has to point at the files: through Review
            messages.append(_("Review the DNS change to finish."))
        else:
            messages.append(_("Unbound now uses it."))
    if config.use_gui and settings.enable_https:
        le.deploy_gui(settings, *pair, config.names[0])
        if le.schedule_restart(settings):
            messages.append(_("Sandia restarts in a few seconds to use it. Open it by the name {name}.", name=config.names[0]))
        else:
            messages.append(_("Restart Sandia to use it: systemctl restart sandia"))
    config.last_ok = 0 if config.last_error else time.time()
    le.save(settings, config)
    log_action(session, request, user, "letsencrypt_issue", ", ".join(config.names), success=not config.last_error)
    if config.last_error:
        set_flash(request, config.last_error, kind="error")
    else:
        set_flash(request, _("Certificate issued.") + " " + " ".join(messages))
    if review is not None:
        return propose_dns(request, session, settings, user, review, "dns_letsencrypt", "Let's Encrypt certificate for DNS", _("DNS now uses the Let's Encrypt certificate."), "/settings")
    return RedirectResponse(BACK, status_code=303)


@router.post(PAGE + "/revert")
async def revert(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Web interface back to its previous certificate (or the self-signed one)."""
    went_to = _("the previous certificate") if le.revert_gui(settings) else _("the self-signed certificate")
    restored = settings.dns_enabled and le.restore_dns_files(settings)
    if restored:
        await le.activate_dns(settings, False, "")
    log_action(session, request, user, "letsencrypt_revert", went_to)
    restarted = le.schedule_restart(settings)
    set_flash(request, _("Went back to {what}.", what=went_to) + " " + (_("Sandia restarts in a few seconds.") if restarted else _("Restart Sandia to use it: systemctl restart sandia")))
    return RedirectResponse(BACK, status_code=303)


@router.post(PAGE + "/off")
async def turn_off(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    """Stops using Let's Encrypt: forgets the names and secrets, web interface back to self-signed."""
    shutil.rmtree(le.base_dir(settings), ignore_errors=True)
    shutil.rmtree(le.trusted_dir(settings), ignore_errors=True)
    shutil.rmtree(le.previous_dir(settings), ignore_errors=True)
    log_action(session, request, user, "letsencrypt_off", "settings and certificates removed")
    restarted = le.schedule_restart(settings)
    set_flash(request, _("Let's Encrypt is turned off. Sandia uses its own certificate again.") + " " + (_("Sandia restarts in a few seconds.") if restarted else _("Restart Sandia to use it: systemctl restart sandia")))
    return RedirectResponse(BACK, status_code=303)
