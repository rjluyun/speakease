"""Twilio inbound voice webhook and ConversationRelay socket."""

from __future__ import annotations

from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import Response

from app.config import Settings
from app.voice.llm import AnthropicIntake
from app.voice.relay import Relay
from app.voice.service import build_inbound_action, build_webhook_result
from app.voice.twiml import INBOUND_ACTION_PATH, INBOUND_PATH, RELAY_PATH

router = APIRouter(tags=["voice"])


@router.post(INBOUND_PATH)
async def inbound_call(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    form = await request.form()
    params = {key: str(value) for key, value in form.multi_items()}
    result = build_webhook_result(
        settings=settings,
        factory=request.app.state.session_factory,
        form=params,
        signature=request.headers.get("X-Twilio-Signature", ""),
        signature_settings=request.headers.get("X-Twilio-Webhooks-Signature-Settings"),
        path=request.url.path,
        query=request.url.query,
        forwarded_proto=request.headers.get("x-forwarded-proto"),
        forwarded_host=request.headers.get("x-forwarded-host"),
        host=request.headers.get("host"),
    )
    return Response(content=result.body, status_code=result.status_code, media_type=result.media_type)


@router.post(INBOUND_ACTION_PATH)
async def inbound_action(request: Request) -> Response:
    """Connect action and the inbound call status callback. Both are signed."""
    settings: Settings = request.app.state.settings
    form = await request.form()
    params = {key: str(value) for key, value in form.multi_items()}
    result = build_inbound_action(
        settings=settings,
        factory=request.app.state.session_factory,
        form=params,
        signature=request.headers.get("X-Twilio-Signature", ""),
        signature_settings=request.headers.get("X-Twilio-Webhooks-Signature-Settings"),
        path=request.url.path,
        query=request.url.query,
        forwarded_proto=request.headers.get("x-forwarded-proto"),
        forwarded_host=request.headers.get("x-forwarded-host"),
        host=request.headers.get("host"),
    )
    return Response(content=result.body, status_code=result.status_code, media_type=result.media_type)


@router.websocket(RELAY_PATH)
async def conversation_relay(websocket: WebSocket) -> None:
    settings: Settings = websocket.app.state.settings
    relay = Relay(
        websocket,
        settings=settings,
        factory=websocket.app.state.session_factory,
        sessions=websocket.app.state.inbound_sessions,
        model=_model(websocket, settings),
    )
    await relay.run()


def _model(websocket: WebSocket, settings: Settings):
    existing = getattr(websocket.app.state, "intake_model", None)
    if existing is not None:
        return existing
    if settings.anthropic_api_key is None:
        return None
    key = settings.anthropic_api_key.get_secret_value().strip()
    if not key:
        return None
    client = AnthropicIntake(
        api_key=key,
        model=settings.anthropic_model,
        max_tokens=settings.anthropic_max_tokens,
        timeout_seconds=settings.anthropic_timeout_seconds,
    )
    websocket.app.state.intake_model = client
    return client
