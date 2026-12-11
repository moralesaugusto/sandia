from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlmodel import Session

from .. import advanced
from ..audit import log_action
from ..config import Settings, get_settings
from ..db import get_session
from ..i18n import _
from ..models import User
from ..rendering import render, set_flash
from ..security import require_role

router = APIRouter()


@router.get("/settings/advanced")
async def advanced_form(
    request: Request,
    user: User = Depends(require_role("admin")),
    settings: Settings = Depends(get_settings),
):
    return render(request, "settings/advanced.html", user=user, options=advanced.get(settings), choices=advanced.CHOICES)


@router.post("/settings/advanced")
async def advanced_submit(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    rollback_banner: str = Form(""),
    rollback_minutes: int = Form(10),
    backups_kept: int = Form(0),
    dhcp_log_mb: int = Form(2),
    dns_log_lines: int = Form(60_000),
    sample_seconds: int = Form(60),
    page_size: int = Form(250),
    session_hours: int = Form(336),
):
    submitted = {
        "rollback_banner": rollback_banner == "on",
        "rollback_minutes": rollback_minutes,
        "backups_kept": backups_kept,
        "dhcp_log_mb": dhcp_log_mb,
        "dns_log_lines": dns_log_lines,
        "sample_seconds": sample_seconds,
        "page_size": page_size,
        "session_hours": session_hours,
    }
    bad = [name for name, value in submitted.items() if value not in advanced.CHOICES[name]]
    if bad:
        set_flash(request, _("Not a valid choice: {names}", names=", ".join(bad)), kind="error")
        return RedirectResponse("/settings/advanced", status_code=303)
    advanced.save(settings, advanced.Advanced(**submitted))
    log_action(session, request, user, "advanced_options_update", " ".join(f"{k}={v}" for k, v in submitted.items()))
    set_flash(request, _("Advanced options saved."))
    return RedirectResponse("/settings/advanced", status_code=303)
