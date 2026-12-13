"""In-memory stand-in for the Anthropic streaming client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator


class ScriptedModel:
    """Yield scripted replies in small chunks, the way a token stream does."""

    def __init__(self) -> None:
        self.scripts: list[str] = []
        self.systems: list[str] = []
        self.messages: list[list[dict[str, str]]] = []
        self.calls = 0

    async def stream_text(self, *, system: str, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        self.calls += 1
        self.systems.append(system)
        self.messages.append(messages)
        if not self.scripts:
            raise RuntimeError("scripted model has no remaining reply")
        text = self.scripts.pop(0)
        for index in range(0, len(text), 8):
            yield text[index : index + 8]
            await asyncio.sleep(0)
