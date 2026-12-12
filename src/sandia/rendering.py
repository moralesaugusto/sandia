from fastapi import Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from . import advanced
from .ai import load_ai_settings
from .i18n import current_language
from .rollback_window import rollback_offer


def render(request: Request, template_name: str, status_code: int = 200, **context) -> HTMLResponse:
    templates = request.app.state.templates
    context.setdefault("user", None)
    context.setdefault("theme", request.session.get("theme", "dark"))
    context["lang"] = current_language()
    # Looked up per request: installing Kea later needs no restart of Sandia.
    context["dhcp_enabled"] = request.app.state.settings.dhcp_enabled
    context["dns_enabled"] = request.app.state.settings.dns_enabled
    if context["user"] is not None:
        # Drives the floating assistant in base.html.
        with Session(request.app.state.engine) as session:
            context["ai_enabled"] = load_ai_settings(session).configured
        if context["user"].role in ("admin", "operator") and advanced.get(request.app.state.settings).rollback_banner:
            settings = request.app.state.settings
            context["rollbacks"] = [offer for offer in (rollback_offer(settings), rollback_offer(settings, "dns") if settings.dns_enabled else None) if offer]
        if context["user"].role in ("admin", "operator"):
            from .pending_changes import open_changes  # imports rendering itself

            context["pending_reviews"] = len(open_changes(request.app.state.settings, context["user"]))
    context["flash"] = request.session.pop("flash", None)
    return templates.TemplateResponse(request, template_name, context, status_code=status_code)


def set_flash(request: Request, message: str, kind: str = "success") -> None:
    request.session["flash"] = {"message": message, "kind": kind}
