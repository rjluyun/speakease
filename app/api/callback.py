"""Twilio webhooks for the deterministic customer callback."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response

from app.config import Settings
from app.voice.callback_service import build_callback_status, build_callback_twiml
from app.voice.twiml import CALLBACK_STATUS_PATH, CALLBACK_TWIML_PATH

router = APIRouter(tags=["callback"])


@router.post(CALLBACK_TWIML_PATH)
async def callback_twiml(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    form = await request.form()
    params = {key: str(value) for key, value in form.multi_items()}
    result = build_callback_twiml(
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


@router.post(CALLBACK_STATUS_PATH)
async def callback_status(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    form = await request.form()
    params = {key: str(value) for key, value in form.multi_items()}
    result = build_callback_status(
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
