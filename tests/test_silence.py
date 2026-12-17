"""Silence countdown: playback estimate, grace, and speaker-stop."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import clock
from app.voice import silence
from app.voice.outbound_service import is_voicemail_greeting
from app.voice.silence import PLAYBACK_PAD_SECONDS, PLAYBACK_WORDS_PER_SECOND, SilenceClock, playback_seconds
from app.voice.twiml import DISCLOSURE


def test_playback_estimate_is_slower_than_real_speech() -> None:
    assert PLAYBACK_WORDS_PER_SECOND == 1.8
    words = " ".join(["word"] * 18)
    assert playback_seconds(words) == pytest.approx(18 / 1.8 + PLAYBACK_PAD_SECONDS)
    assert playback_seconds("") == 0.0
    # The welcome greeting is longer than the default 15s silence window, which
    # is why the countdown cannot start when the socket opens.
    assert playback_seconds(DISCLOSURE) > 15


def test_estimate_end_then_grace_then_window(monkeypatch: pytest.MonkeyPatch) -> None:
    moment = _freeze(monkeypatch)
    tracker = SilenceClock()
    monkeypatch.setattr(silence, "playback_seconds", lambda _text: 0.4)
    tracker.expect_playback("hello there")
    _advance(moment, 0.2)
    tracker.mark_quiet_if_ready()
    assert tracker.agent_busy() is True
    assert tracker.stopped_at is None
    _advance(moment, 0.2)
    tracker.mark_quiet_if_ready()
    assert tracker.agent_busy() is False
    assert tracker.window_elapsed(0.3, 0.5) is False
    _advance(moment, 0.3)
    assert tracker.window_elapsed(0.3, 0.5) is False
    _advance(moment, 0.5)
    assert tracker.window_elapsed(0.3, 0.5) is True


def test_speaker_on_holds_past_the_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    moment = _freeze(monkeypatch)
    tracker = SilenceClock()
    monkeypatch.setattr(silence, "playback_seconds", lambda _text: 0.3)
    tracker.expect_playback("a longer line")
    tracker.note_speaker(True)
    _advance(moment, 1.0)
    tracker.mark_quiet_if_ready()
    assert tracker.agent_busy() is True
    assert tracker.stopped_at is None
    assert tracker.window_elapsed(0.2, 0.2) is False
    tracker.note_speaker(False)
    assert tracker.window_elapsed(0.2, 0.2) is False
    _advance(moment, 0.2)
    assert tracker.window_elapsed(0.2, 0.4) is False
    _advance(moment, 0.4)
    assert tracker.window_elapsed(0.2, 0.4) is True


def test_speaker_stop_restarts_a_countdown_the_estimate_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    moment = _freeze(monkeypatch)
    tracker = SilenceClock()
    monkeypatch.setattr(silence, "playback_seconds", lambda _text: 0.4)
    tracker.expect_playback("hello")
    _advance(moment, 0.4)
    tracker.mark_quiet_if_ready()
    _advance(moment, 0.2)
    assert tracker.window_elapsed(0.2, 1.0) is False
    old_anchor = tracker.silence_anchor
    assert old_anchor is not None
    _advance(moment, 0.5)
    assert tracker.window_elapsed(0.2, 1.0) is False
    tracker.note_speaker(False)
    assert tracker.silence_anchor is None
    # Past the old deadline (0.5s of the 1.0s window remained) and still inside
    # the restarted grace plus window.
    _advance(moment, 0.6)
    tracker.mark_quiet_if_ready()
    assert tracker.window_elapsed(0.2, 1.0) is False
    _advance(moment, 0.7)
    assert tracker.window_elapsed(0.2, 1.0) is True


def test_repeated_speaker_stop_does_not_push_the_window_back(monkeypatch: pytest.MonkeyPatch) -> None:
    moment = _freeze(monkeypatch)
    tracker = SilenceClock()
    tracker.note_speaker(True)
    tracker.note_speaker(False)
    stopped = tracker.stopped_at
    _advance(moment, 0.2)
    tracker.note_speaker(False)
    assert tracker.stopped_at == stopped


def test_generating_pauses_until_the_turn_finishes(monkeypatch: pytest.MonkeyPatch) -> None:
    moment = _freeze(monkeypatch)
    tracker = SilenceClock()
    monkeypatch.setattr(silence, "playback_seconds", lambda _text: 0.2)
    tracker.expect_playback("welcome")
    tracker.begin_generating()
    _advance(moment, 1.0)
    tracker.mark_quiet_if_ready()
    assert tracker.agent_busy() is True
    assert tracker.window_elapsed(0.1, 0.1) is False
    tracker.end_generating()
    tracker.mark_quiet_if_ready()
    assert tracker.stopped_at == moment["wall"]
    assert tracker.window_elapsed(0.2, 0.2) is False


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Please leave a message after the tone.", True),
        ("Leave your message after the beep.", True),
        ("The mailbox says the person is not available.", True),
        ("Hello, this is the test desk.", False),
        ("The large pepperoni is available.", False),
        ("", False),
    ],
)
def test_voicemail_phrases_match_the_greeting_only(text: str, expected: bool) -> None:
    assert is_voicemail_greeting(text) is expected


def _freeze(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    moment: dict[str, object] = {
        "mono": 1_000.0,
        "wall": datetime(2026, 6, 1, tzinfo=timezone.utc),
    }
    monkeypatch.setattr(silence.time, "monotonic", lambda: moment["mono"])
    monkeypatch.setattr(clock, "utcnow", lambda: moment["wall"])
    return moment


def _advance(moment: dict[str, object], seconds: float) -> None:
    moment["mono"] = float(moment["mono"]) + seconds
    wall = moment["wall"]
    assert isinstance(wall, datetime)
    moment["wall"] = wall + timedelta(seconds=seconds)
