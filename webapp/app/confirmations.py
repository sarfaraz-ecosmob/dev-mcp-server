"""Human-in-the-loop approval gate for mutating tool calls.

When the agent is about to run a tool that changes cluster state it creates a
token, streams a ``confirm`` event to the browser and waits. The browser POSTs
``/api/chat/confirm`` with the token, which resolves the future. A timeout or a
closed stream is treated as a denial, so a mutating call can never run
unattended by accident.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any


class Gate:
    """Tracks pending approvals. Tokens are random, so one gate is enough."""

    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Future[bool]] = {}

    def new(self, step: dict[str, Any] | None = None) -> str:
        token = uuid.uuid4().hex
        self._pending[token] = asyncio.get_running_loop().create_future()
        if step is not None:
            step["approval_token"] = token
        return token

    async def wait(self, token: str, timeout: float) -> bool:
        future = self._pending.get(token)
        if future is None:
            return False
        try:
            return bool(await asyncio.wait_for(future, timeout=max(timeout, 1.0)))
        except asyncio.TimeoutError:
            return False
        except asyncio.CancelledError:
            raise
        finally:
            self._pending.pop(token, None)
            if not future.done():
                future.cancel()

    def resolve(self, token: str, approved: bool) -> bool:
        future = self._pending.get(token)
        if future is None or future.done():
            return False
        future.set_result(approved)
        return True

    async def discard(self, token: str) -> None:
        future = self._pending.pop(token, None)
        if future is not None and not future.done():
            future.set_result(False)


GATE = Gate()


def resolve(token: str, approved: bool) -> bool:
    return GATE.resolve(token, approved)
