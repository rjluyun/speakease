"""Twilio outbound dialer.

The worker calls ``place_call``. Tests pass a fake that records the arguments
and returns a CallSid. The live client is constructed only when a call is placed.
"""

from __future__ import annotations

from typing import Protocol

from twilio.rest import Client

from app.config import Settings


class OutboundDialError(RuntimeError):
    """Twilio did not accept the outbound call."""


class CallDialer(Protocol):
    def place_call(
        self,
        *,
        to: str,
        from_number: str,
        twiml_url: str,
        status_callback_url: str,
        timeout_seconds: int,
        time_limit_seconds: int,
        machine_detection: str = "Enable",
    ) -> str:
        """Return the Twilio CallSid for the new call."""


class TwilioDialer:
    """Places one call with the Calls API. Recording stays off.

    ``machine_detection="Enable"`` with ``async_amd`` false asks Twilio to
    include ``AnsweredBy`` on the TwiML request. The target leg still connects
    a ``machine_*`` result to ConversationRelay; only ``fax`` is hung up.
    ``timeout`` is how long Twilio rings before ``no-answer``. ``time_limit``
    caps the connected call.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def place_call(
        self,
        *,
        to: str,
        from_number: str,
        twiml_url: str,
        status_callback_url: str,
        timeout_seconds: int,
        time_limit_seconds: int,
        machine_detection: str = "Enable",
    ) -> str:
        account_sid = (self._settings.twilio_account_sid or "").strip()
        secret = self._settings.twilio_auth_token
        token = secret.get_secret_value().strip() if secret is not None else ""
        if not account_sid or not token:
            raise OutboundDialError("Twilio credentials are not configured")
        client = Client(account_sid, token)
        call = client.calls.create(
            to=to,
            from_=from_number,
            url=twiml_url,
            method="POST",
            status_callback=status_callback_url,
            status_callback_method="POST",
            status_callback_event=["initiated", "ringing", "answered", "completed"],
            timeout=timeout_seconds,
            time_limit=time_limit_seconds,
            machine_detection=machine_detection,
            # Synchronous AMD so AnsweredBy is on this TwiML request. Async AMD
            # would fetch TwiML before the result and hide fax from this check.
            async_amd=False,
            record=False,
        )
        sid = getattr(call, "sid", None)
        if not isinstance(sid, str) or not sid.startswith("CA"):
            raise OutboundDialError("Twilio did not return a call sid")
        return sid

    def lookup_attempt(self, *, attempt: str, to: str, from_number: str) -> str | None:
        """Find a call whose URL contains ``attempt``, or None when it does not.

        Used after a restart when a placeholder row was committed and the
        CallSid was never stored. A miss means Twilio has no matching call.
        """
        account_sid = (self._settings.twilio_account_sid or "").strip()
        secret = self._settings.twilio_auth_token
        token = secret.get_secret_value().strip() if secret is not None else ""
        if not account_sid or not token or not attempt or not to or not from_number:
            return None
        client = Client(account_sid, token)
        needle = f"attempt={attempt}"
        for call in client.calls.list(to=to, from_=from_number, limit=20):
            url = str(getattr(call, "url", "") or "")
            status_callback = str(getattr(call, "status_callback", "") or "")
            if needle not in url and needle not in status_callback:
                continue
            sid = getattr(call, "sid", None)
            if isinstance(sid, str) and sid.startswith("CA"):
                return sid
        return None
