import httpx
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel
from sqlmodel import Session

from ..ai import (
    CONTEXT_SIZES,
    DEFAULT_CONTEXT_SIZE,
    SYSTEM_PROMPT,
    build_context,
    chat_stream,
    clean_history,
    list_models,
    load_ai_settings,
    normalize_ollama_url,
    system_prompt,
)
from ..audit import log_action
from ..change_impact import impact_as_text
from ..config import Settings, get_settings
from ..db import get_session
from ..dhcpd import ParseError
from ..dhcpd.backend import get_backend, live_config_text
from ..diff import unified_diff_lines
from ..i18n import _
from ..models import User
from ..pending_changes import assess
from ..pending_changes import load as load_pending
from ..rendering import render, set_flash
from ..security import require_login, require_role

router = APIRouter()

MAX_CONNECT_TIMEOUT = 120
MAX_REPLY_TIMEOUT = 3600
MAX_PROMPT_CHARS = 8000


class ChatRequest(BaseModel):
    messages: list
    review_token: str | None = None


def _review_text(settings: Settings, token: str | None, user: User) -> str | None:
    if not token:
        return None
    change = load_pending(settings, token, user)
    if change is None:
        return "(The pending change is no longer available; it was applied, cancelled or expired.)"
    try:
        return impact_as_text(assess(settings, change)) + "\n\nDiff:\n" + "\n".join(
            unified_diff_lines(get_backend(settings).raw_text(live_config_text(settings) or ""), change.text, get_backend(settings).backup_prefix)
        )
    except ParseError as exc:
        return f"(The impact could not be computed: {exc})"


@router.get("/settings/ai")
async def ai_settings_form(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
):
    return render(request, "settings/ai.html", user=user, ai=load_ai_settings(session), default_prompt=SYSTEM_PROMPT, context_sizes=CONTEXT_SIZES)


@router.post("/settings/ai")
async def ai_settings_submit(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    ollama_url: str = Form(""),
    model: str = Form(""),
    connect_timeout: int = Form(10),
    reply_timeout: int = Form(300),
    context_size: int = Form(DEFAULT_CONTEXT_SIZE),
    system_prompt_text: str = Form("", alias="system_prompt"),
):
    try:
        url = normalize_ollama_url(ollama_url)
    except ValueError as exc:
        set_flash(request, str(exc), kind="error")
        return RedirectResponse("/settings/ai", status_code=303)

    if not 1 <= connect_timeout <= MAX_CONNECT_TIMEOUT or not 1 <= reply_timeout <= MAX_REPLY_TIMEOUT:
        set_flash(
            request,
            _("Timeouts must be 1-{connect} seconds (connect) and 1-{reply} seconds (reply).", connect=MAX_CONNECT_TIMEOUT, reply=MAX_REPLY_TIMEOUT),
            kind="error",
        )
        return RedirectResponse("/settings/ai", status_code=303)

    if context_size not in CONTEXT_SIZES:
        set_flash(request, _("Choose one of the listed context sizes."), kind="error")
        return RedirectResponse("/settings/ai", status_code=303)

    prompt = system_prompt_text.replace("\r\n", "\n").strip()
    if len(prompt) > MAX_PROMPT_CHARS:
        set_flash(request, _("The system prompt is limited to {n} characters.", n=MAX_PROMPT_CHARS), kind="error")
        return RedirectResponse("/settings/ai", status_code=303)

    ai = load_ai_settings(session)
    ai.ollama_url = url
    ai.model = model.strip()
    ai.connect_timeout = connect_timeout
    ai.reply_timeout = reply_timeout
    ai.context_size = context_size
    ai.system_prompt = "" if prompt in ("", SYSTEM_PROMPT.strip()) else prompt
    session.add(ai)
    session.commit()

    log_action(session, request, user, "ai_settings_update", f"ollama_url={ai.ollama_url or '-'} model={ai.model or '-'} connect_timeout={ai.connect_timeout} reply_timeout={ai.reply_timeout} context_size={ai.context_size} custom_prompt={bool(ai.system_prompt)}")
    set_flash(request, _("AI settings saved.") if ai.configured else _("AI settings saved. The assistant stays off until both a server and a model are set."))
    return RedirectResponse("/settings/ai", status_code=303)


@router.get("/settings/ai/models")
async def ai_models(
    request: Request,
    user: User = Depends(require_role("admin")),
    session: Session = Depends(get_session),
    ollama_url: str = "",
):
    models, error = [], None
    try:
        url = normalize_ollama_url(ollama_url)
        if not url:
            error = _("Enter the Ollama server address first.")
        else:
            models = await list_models(url, load_ai_settings(session).connect_timeout)
            if not models:
                error = _("Ollama at {url} has no models installed (run 'ollama pull <model>' on that host).", url=url)
    except ValueError as exc:
        error = str(exc)
    except httpx.HTTPError as exc:
        error = _("Could not reach Ollama at {url}: {error}", url=url, error=f"{type(exc).__name__}: {exc}")
    return render(request, "settings/_ai_models.html", user=user, models=models, error=error)


@router.post("/ai/chat")
async def ai_chat(
    body: ChatRequest,
    user: User = Depends(require_login),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
):
    ai = load_ai_settings(session)
    if not ai.configured:
        return PlainTextResponse(_("The AI assistant is not configured. An admin can set it up under System > AI Settings."), status_code=409)

    history = clean_history(body.messages)
    if not history:
        return PlainTextResponse(_("No question to answer."), status_code=400)

    context = await build_context(settings, _review_text(settings, body.review_token, user))
    server = get_backend(settings).label + (" and the Unbound DNS resolver" if settings.dns_enabled else "")
    messages = [{"role": "system", "content": f"{system_prompt(server, ai.system_prompt)}\n\n{context}"}, *history]
    return StreamingResponse(chat_stream(ai.ollama_url, ai.model, messages, ai.connect_timeout, ai.reply_timeout, ai.context_size), media_type="text/plain; charset=utf-8")
