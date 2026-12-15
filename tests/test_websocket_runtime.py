"""The ConversationRelay socket needs a WebSocket stack inside uvicorn.

Plain ``uvicorn`` accepts the HTTP app and then rejects the upgrade. The
first live call logged "No supported WebSocket library detected" and
``GET /twilio/conversation-relay`` 404.
"""

from __future__ import annotations

import importlib
from pathlib import Path


def test_uvicorn_can_import_a_websocket_implementation() -> None:
    found = None
    for name in ("websockets", "wsproto"):
        try:
            importlib.import_module(name)
        except ImportError:
            continue
        found = name
        break
    assert found is not None, "install uvicorn[standard], or install websockets or wsproto"
    from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol

    assert AutoWebSocketsProtocol is not None


def test_requirements_pin_uvicorn_standard_and_websockets() -> None:
    text = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text()
    assert "uvicorn[standard]==0.56.0" in text
    assert "websockets==17.4" in text
    assert "\nuvicorn==0.56.0\n" not in f"\n{text}\n"
