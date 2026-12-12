import time

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlmodel import Session

from ..audit import log_action
from ..config import Settings, get_settings
from ..db import get_session
from ..dhcpd import ParseError
from ..dhcpd.apply import apply_new_config, config_lock, validate_text
from ..dhcpd.backend import file_sha, get_backend, live_config_text
from ..diff import unified_diff_lines
from ..dns.review import assess_dns
from ..dns.target import target_for
from ..i18n import _
from ..models import User
from ..pending_changes import PendingChange, assess, discard, load, open_changes
from ..rendering import render, set_flash
from ..rollback_window import clear_apply, record_apply, rollback_offer
from ..security import require_role

router = APIRouter()


def _pending(settings: Settings, token: str, user: User) -> PendingChange:
    change = load(settings, token, user)
    if change is None:
        raise HTTPException(status_code=404, detail=_("This change is no longer pending. Make the edit again."))
    return change


def _local_url(url: str) -> str:
    return url if url.startswith("/") and not url.startswith("//") else "/"


@router.get("/config/review/{token}")
async def review_page(
    token: str,
    request: Request,
    user: User = Depends(require_role("operator")),
    settings: Settings = Depends(get_settings),
):
    change = _pending(settings, token, user)
    target = target_for(settings, change.target)
    if change.target == "dns":
        live_text = target.conf_path.read_text() if target.conf_path.exists() else ""
        raw_live, prefix = live_text, target.backup_prefix
    else:
        backend = get_backend(settings)
        live_text = live_config_text(settings) or ""
        raw_live, prefix = (backend.raw_text(live_text) if live_text else ""), backend.backup_prefix

    checked = await validate_text(settings, change.text, target)

    impact, dns_impact, parse_error = None, None, None
    try:
        if change.target == "dns":
            dns_impact = assess_dns(live_text, change.text, settings.dummy_data or settings.unbound_control_socket.exists())
        else:
            impact = assess(settings, change)
    except ParseError as exc:
        parse_error = str(exc)

    return render(
        request,
        "config/review.html",
        user=user,
        change=change,
        impact=impact,
        dns_impact=dns_impact,
        parse_error=parse_error,
        check_ok=checked.ok,
        check_output=(checked.stderr or checked.stdout).strip(),
        stale=file_sha(target.conf_path) != change.base_sha,
        lines=unified_diff_lines(raw_live, change.text, prefix),
    )


@router.get("/config/pending")
async def pending_list(
    request: Request,
    user: User = Depends(require_role("operator")),
    settings: Settings = Depends(get_settings),
):
    """Changes this user prepared and left without applying or discarding."""
    return render(request, "config/pending.html", user=user, changes=open_changes(settings, user), now=time.time())


@router.post("/config/review/{token}/apply")
async def review_apply(
    token: str,
    request: Request,
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    change = _pending(settings, token, user)
    discard(settings, token)
    # Held from the stale check to record_apply, so no other apply or
    # rollback can change the config in between (SEC-2026-02, fixed).
    target = target_for(settings, change.target)
    async with config_lock:
        if file_sha(target.conf_path) != change.base_sha:
            set_flash(request, _("The configuration changed after this edit was prepared, so it was not applied. Make the edit again."), kind="error")
            return RedirectResponse(change.return_url, status_code=303)

        result = await apply_new_config(settings, change.text, target)
        if not result.ok:
            log_action(session, request, user, f"{change.action}_failed", result.output, success=False)
            set_flash(request, _("Apply failed ({stage}): {output}", stage=result.stage, output=result.output), kind="error")
            return RedirectResponse(change.return_url, status_code=303)

        if result.backup is not None:
            record_apply(settings, result.backup.name, user.username, change.action, change.target)
    log_action(session, request, user, change.action, change.detail)
    set_flash(request, change.success_message)
    return RedirectResponse(change.return_url, status_code=303)


@router.post("/config/review/{token}/cancel")
async def review_cancel(
    token: str,
    request: Request,
    back: str = Form(""),
    user: User = Depends(require_role("operator")),
    settings: Settings = Depends(get_settings),
):
    change = _pending(settings, token, user)
    discard(settings, token)
    set_flash(request, _("Change discarded. Nothing was applied."))
    return RedirectResponse(_local_url(back) if back else change.return_url, status_code=303)


@router.post("/config/rollback")
async def rollback_last_apply(
    request: Request,
    user: User = Depends(require_role("operator")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    next_url: str = Form("/"),
    target: str = Form("dhcp"),
):
    # The offer is checked and consumed under the lock, so two rollbacks (or
    # a rollback racing an apply) can't both act on it (SEC-2026-02, fixed).
    target = "dns" if target == "dns" else "dhcp"
    async with config_lock:
        offer = rollback_offer(settings, target)
        if offer is None:
            set_flash(request, _("There is no recent change to roll back."), kind="error")
            return RedirectResponse(_local_url(next_url), status_code=303)

        result = await apply_new_config(settings, (settings.backup_dir / offer.backup).read_text(), target_for(settings, target))
        if not result.ok:
            log_action(session, request, user, "config_rollback_failed", result.output, success=False)
            set_flash(request, _("Rollback failed ({stage}): {output}", stage=result.stage, output=result.output), kind="error")
            return RedirectResponse(_local_url(next_url), status_code=303)

        clear_apply(settings, target)
    log_action(session, request, user, "config_rollback", f"{offer.action} -> {offer.backup}")
    set_flash(request, _("Rolled back to the configuration before the last change ({backup}).", backup=offer.backup))
    return RedirectResponse(_local_url(next_url), status_code=303)


@router.post("/config/rollback/keep")
async def keep_last_apply(
    request: Request,
    user: User = Depends(require_role("operator")),
    settings: Settings = Depends(get_settings),
    next_url: str = Form("/"),
    target: str = Form("dhcp"),
):
    clear_apply(settings, "dns" if target == "dns" else "dhcp")
    return RedirectResponse(_local_url(next_url), status_code=303)
