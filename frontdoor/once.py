"""Answer each message id once: the first answer is stored, repeats get it back.

Used by the HTTP front door (Standard Webhooks webhook-id) and the relay
(message_id). Copies of one id that arrive while the first is still being
answered wait for it, so the work runs once. The stored answers live in the
front door's SQLite store, so they survive a restart.
"""
import asyncio
from collections.abc import Awaitable, Callable

from .store import Store

Answer = tuple[int, str | None, bytes]  # (status, media_type, body)


class Once:
    def __init__(self, store: Store):
        self.store = store
        self._in_flight: dict[str, asyncio.Event] = {}

    async def run(self, key: str, produce: Callable[[], Awaitable[Answer | None]]
                  ) -> tuple[Answer | None, bool]:
        """Returns (answer, repeated). produce() may return None for an answer that
        must not be stored (e.g. a server error): a later copy then runs again."""
        while True:
            saved = self.store.get_webhook_response(key)
            if saved:
                return (saved["status"], saved["media_type"], bytes(saved["body"])), True
            event = self._in_flight.get(key)
            if event is None:
                break
            await event.wait()  # first copy done (or failed: then this copy runs it)
        event = self._in_flight[key] = asyncio.Event()
        try:
            answer = await produce()
            if answer is not None:
                self.store.save_webhook_response(key, *answer)
            return answer, False
        finally:
            del self._in_flight[key]
            event.set()
