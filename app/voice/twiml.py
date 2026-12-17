"""TwiML for the inbound ConversationRelay leg.

Attribute names match Twilio's ConversationRelay noun. The per-call token is a
``<Parameter>`` value, never part of the WebSocket URL. ``<Connect action>``
is where Twilio reports that the relay session ended, including a socket that
never connected.
"""

from __future__ import annotations

from urllib.parse import urlparse
from xml.sax.saxutils import quoteattr

INBOUND_PATH = "/twilio/voice/inbound"
# Connect action, and the number's call-status callback. Both release the cap.
INBOUND_ACTION_PATH = "/twilio/voice/inbound/action"
RELAY_PATH = "/twilio/conversation-relay"
OUTBOUND_TWIML_PATH = "/twilio/voice/outbound"
OUTBOUND_STATUS_PATH = "/twilio/voice/outbound/status"
OUTBOUND_RELAY_PATH = "/twilio/conversation-relay/outbound"
CALLBACK_TWIML_PATH = "/twilio/voice/callback"
CALLBACK_STATUS_PATH = "/twilio/voice/callback/status"

# Spoken by Twilio as welcomeGreeting, before the model talks.
DISCLOSURE = (
    "This is SpeakEase, an AI research prototype. "
    "This is a simulated test call. I can't place real orders, bookings, or payments, "
    "and I can't take medical or insurance details. "
    "You can do a food order, a support question, an appointment, a restaurant reservation, "
    "or an item availability check. What should this test cover?"
)

_HINTS = "Margherita,Pepperoni,Veggie Supreme,small,medium,large,appointment,reservation,availability,budget"

# Speech settings verified against Twilio's ConversationRelay noun and turn-detection docs:
# https://www.twilio.com/docs/voice/conversationrelay/conversationrelay-noun
# https://www.twilio.com/docs/voice/conversationrelay/turn-detection
# turnDetection uses Twilio's model so a mid-sentence pause does not end the turn.
# turnMinSilence is 1000ms (allowed 100-2000). speechTimeout is 2000ms, which is more
# than 300ms above turnMinSilence, as that page requires. interruptSensitivity medium
# and ignoreBackchannel stop short "yeah" / "okay" from cutting the agent off.
# speechModel is left unset: for Deepgram en-US the documented default is nova-3-general.
# Flux is not set because it bypasses Twilio turn detection. reportInputDuringAgentSpeech
# stays at the documented default none; barge-in still arrives after interruptible
# playback stops, and the relay keeps that utterance's extraction.
_RELAY_SPEECH = (
    'welcomeGreetingInterruptible="any" '
    'language="en-US" '
    'ttsProvider="Google" '
    'voice="en-US-Chirp3-HD-Aoede" '
    'transcriptionProvider="Deepgram" '
    'turnDetection="true" '
    'turnMinSilence="1000" '
    'speechTimeout="2000" '
    'interruptible="any" '
    'interruptSensitivity="medium" '
    'ignoreBackchannel="true" '
)


def inbound_action_url(public_base_url: str) -> str:
    """Absolute URL Twilio requests when the inbound relay session ends."""
    return f"{public_base_url.rstrip('/')}{INBOUND_ACTION_PATH}"


def websocket_url(public_base_url: str) -> str:
    """Map the public origin to the ConversationRelay socket URL.

    Twilio requires ``wss://`` for a production socket. ``https`` becomes
    ``wss`` and ``http`` becomes ``ws`` so local tests can still connect.
    """
    parsed = urlparse(public_base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}{RELAY_PATH}"


def conversation_relay_twiml(*, public_base_url: str, token: str) -> str:
    url = websocket_url(public_base_url)
    action = inbound_action_url(public_base_url)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        f"<Connect action={quoteattr(action)} method=\"POST\">"
        "<ConversationRelay "
        f"url={quoteattr(url)} "
        f"welcomeGreeting={quoteattr(DISCLOSURE)} "
        # speaker-events reports agentSpeaking on/off so silence starts after playback.
        'events="speaker-events" '
        f"{_RELAY_SPEECH}"
        f"hints={quoteattr(_HINTS)}>"
        f"<Parameter name=\"callToken\" value={quoteattr(token)}/>"
        "</ConversationRelay></Connect></Response>"
    )


# Spoken once, by Twilio, before the server's opening summary. The relay
# opening must not repeat it.
OUTBOUND_GREETING = (
    "This is SpeakEase, an automated AI making a simulated test call. "
    "This is not a real order, booking, payment, or medical inquiry."
)


def outbound_websocket_url(public_base_url: str) -> str:
    parsed = urlparse(public_base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return f"{scheme}://{parsed.netloc}{OUTBOUND_RELAY_PATH}"


def outbound_conversation_relay_twiml(*, public_base_url: str, token: str) -> str:
    """TwiML for the target leg. The token is a parameter, not a query string."""
    url = outbound_websocket_url(public_base_url)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response><Connect>"
        "<ConversationRelay "
        f"url={quoteattr(url)} "
        f"welcomeGreeting={quoteattr(OUTBOUND_GREETING)} "
        # speaker-events reports agentSpeaking on/off so silence starts after playback.
        'events="speaker-events" '
        f"{_RELAY_SPEECH}"
        f"hints={quoteattr(_HINTS)}>"
        f"<Parameter name=\"callToken\" value={quoteattr(token)}/>"
        "</ConversationRelay></Connect></Response>"
    )


def hangup() -> str:
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'


def callback_message_twiml(message: str, *, pause_seconds: int = 1) -> str:
    """Deterministic TTS: a short pause, the outcome, one repeat. No model.

    The pause gives a voicemail greeting a moment to finish when machine
    detection returns before the beep. The message is spoken twice so a
    clipped greeting does not erase the only copy.
    """
    pause = max(1, min(int(pause_seconds), 5))
    spoken = f"<Say>{_xml_text(message)}</Say>"
    gap = f'<Pause length="{pause}"/>'
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response>{gap}{spoken}{gap}{spoken}</Response>"
    )


def say_and_hangup(message: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Say>{_xml_text(message)}</Say><Hangup/></Response>"
    )


def _xml_text(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
