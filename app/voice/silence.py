"""Silence window shared by the inbound and outbound relays.

The countdown starts only after the agent stops speaking, then waits a grace
period, then the configured silence window. Generating a reply and Twilio's
``agentSpeaking`` event both pause it. A speaker-stop restarts that wait even
when a short playback estimate already opened the window. If the event never
arrives, a conservative word-rate estimate is the end of playback.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app import clock

# Slower than measured Chirp speech (about 1.9 words per second) so the tail
# of a line is not treated as silence when the speaker-stop event is missing.
PLAYBACK_WORDS_PER_SECOND = 1.8
PLAYBACK_PAD_SECONDS = 0.3
POLL_SECONDS = 0.05


def playback_seconds(text: str) -> float:
    """Conservative spoken duration for one TTS line. Empty text is zero."""
    words = [word for word in text.split() if word]
    if not words:
        return 0.0
    return len(words) / PLAYBACK_WORDS_PER_SECOND + PLAYBACK_PAD_SECONDS


@dataclass
class SilenceClock:
    """Playback hold and the silence countdown that follows it."""

    speaker_on: bool = False
    generating: bool = False
    # monotonic time when queued TTS is expected to have finished.
    local_quiet_at: float = 0.0
    # True after speaker-stop or a caller barge-in closed the current audio.
    speaker_stopped: bool = False
    # When playback ended. Grace runs from here. None while the agent is busy.
    stopped_at: datetime | None = None
    # When the silence window itself started (after grace).
    silence_anchor: datetime | None = None
    _generations: int = field(default=0, repr=False)

    def expect_playback(self, text: str) -> None:
        """Hold the countdown until this line has had time to play.

        Lines queue behind audio already armed, matching preemptible false.
        A new line is not covered by an earlier speaker-stop.
        """
        duration = playback_seconds(text)
        if duration <= 0:
            return
        now = time.monotonic()
        base = now if self.local_quiet_at <= now else self.local_quiet_at
        self.local_quiet_at = base + duration
        self.speaker_stopped = False
        self.stopped_at = None
        self.silence_anchor = None

    def begin_generating(self) -> None:
        """A model turn is in flight. Silence does not accumulate."""
        self._generations += 1
        self.generating = True
        self.stopped_at = None
        self.silence_anchor = None

    def end_generating(self) -> None:
        """One model turn finished. Nested turns keep the hold."""
        self._generations = max(0, self._generations - 1)
        self.generating = self._generations > 0
        if self.generating:
            self.stopped_at = None
            self.silence_anchor = None

    def note_speaker(self, on: bool) -> None:
        """Twilio ``agentSpeaking`` on or off.

        Off restarts the grace period from this moment, including when the
        playback estimate already started the countdown. A repeated off does
        not push the window back again.
        """
        if on:
            self.speaker_on = True
            self.speaker_stopped = False
            self.stopped_at = None
            self.silence_anchor = None
            return
        if self.speaker_stopped and not self.speaker_on:
            return
        self.speaker_on = False
        self.speaker_stopped = True
        self.local_quiet_at = time.monotonic()
        self.stopped_at = clock.utcnow()
        self.silence_anchor = None

    def note_caller(self, *, end_playback: bool) -> None:
        """The caller did something. That is not silence.

        A finished turn or a barge-in stops our playback hold so the next
        window starts after the reply. A partial leaves agent playback alone.
        """
        self.stopped_at = None
        self.silence_anchor = None
        if not end_playback:
            return
        self.speaker_on = False
        self.speaker_stopped = True
        self.local_quiet_at = time.monotonic()

    def agent_busy(self) -> bool:
        """True while a reply is being generated or is still playing."""
        if self.generating or self.speaker_on:
            return True
        if self.speaker_stopped:
            return False
        return time.monotonic() < self.local_quiet_at

    def mark_quiet_if_ready(self) -> None:
        """Stamp playback end when the estimate expires and no event arrived."""
        if self.agent_busy():
            self.stopped_at = None
            self.silence_anchor = None
            return
        if self.stopped_at is None:
            self.stopped_at = clock.utcnow()
            self.silence_anchor = None

    def window_elapsed(self, grace_seconds: float, window_seconds: float) -> bool:
        """True when grace and the silence window have both passed."""
        if self.stopped_at is None:
            return False
        grace = max(0.0, grace_seconds)
        since_stop = (clock.utcnow() - self.stopped_at).total_seconds()
        if since_stop + 0.01 < grace:
            self.silence_anchor = None
            return False
        if self.silence_anchor is None:
            self.silence_anchor = self.stopped_at + timedelta(seconds=grace)
        idle = (clock.utcnow() - self.silence_anchor).total_seconds()
        return idle + 0.01 >= max(0.0, window_seconds)

    def sleep_for(self, grace_seconds: float, window_seconds: float) -> float:
        """How long the watcher can nap before it must look again."""
        if self.generating or self.speaker_on:
            return POLL_SECONDS
        if not self.speaker_stopped:
            remaining_audio = self.local_quiet_at - time.monotonic()
            if remaining_audio > 0:
                return max(0.01, min(POLL_SECONDS, remaining_audio))
        if self.stopped_at is None:
            return POLL_SECONDS
        now = clock.utcnow()
        if self.silence_anchor is None:
            remaining = grace_seconds - (now - self.stopped_at).total_seconds()
            return max(0.01, min(POLL_SECONDS, remaining))
        remaining = window_seconds - (now - self.silence_anchor).total_seconds()
        return max(0.01, min(POLL_SECONDS, remaining))


async def run_silence_watch(
    tracker: SilenceClock,
    *,
    is_done: Callable[[], bool],
    grace_seconds: Callable[[], float],
    window_seconds: Callable[[], float],
    hang_up: Callable[[], bool],
    on_check: Callable[[], Awaitable[None]],
    on_hangup: Callable[[], Awaitable[None]],
) -> None:
    """Ask once, then end the call, and only after playback plus grace."""
    while not is_done():
        grace = float(grace_seconds())
        window = float(window_seconds())
        tracker.mark_quiet_if_ready()
        if tracker.agent_busy() or not tracker.window_elapsed(grace, window):
            await asyncio.sleep(tracker.sleep_for(grace, window))
            continue
        tracker.mark_quiet_if_ready()
        if tracker.agent_busy() or is_done() or not tracker.window_elapsed(grace, window):
            continue
        if hang_up():
            await on_hangup()
            return
        await on_check()
