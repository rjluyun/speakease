"""Twilio webhooks and ConversationRelay socket for the target leg."""

from __future__ import annotations

from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import Response

from app.config import Settings
from app.voice.llm import AnthropicIntake
from app.voice.outbound_relay import OutboundRelay
from app.voice.outbound_service import build_outbound_status, build_outbound_twiml
from app.voice.twiml import OUTBOUND_RELAY_PATH, OUTBOUND_STATUS_PATH, OUTBOUND_TWIML_PATH

router = APIRouter(tags=["outbound"])


@router.post(OUTBOUND_TWIML_PATH)
async def outbound_twiml(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    form = await request.form()
    params = {key: str(value) for key, value in form.multi_items()}
    result = build_outbound_twiml(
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


@router.post(OUTBOUND_STATUS_PATH)
async def outbound_status(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    form = await request.form()
    params = {key: str(value) for key, value in form.multi_items()}
    result = build_outbound_status(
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


@router.websocket(OUTBOUND_RELAY_PATH)
async def outbound_relay(websocket: WebSocket) -> None:
    settings: Settings = websocket.app.state.settings
    relay = OutboundRelay(
        websocket,
        settings=settings,
        factory=websocket.app.state.session_factory,
        sessions=websocket.app.state.outbound_sessions,
        model=_model(websocket, settings),
    )
    await relay.run()


def _model(websocket: WebSocket, settings: Settings):
    existing = getattr(websocket.app.state, "outbound_model", None)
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
    websocket.app.state.outbound_model = client
    return client
