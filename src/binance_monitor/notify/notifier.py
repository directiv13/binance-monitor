"""Concrete event sink: Telegram topic messages + Pushover + pinned refresh.

Delivery is asynchronous: the sink methods only enqueue and return at once, and background
workers (:meth:`Notifier.run`) do the network calls. Monitors call the sink from their stream
reader, so a slow Telegram (flood-control sleeps of ~40 s) must never stall the reader — a
stalled reader stops consuming WebSocket frames and the connection dies on keepalive timeout.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Protocol

from binance_monitor.binance.models import SymbolInfo
from binance_monitor.monitor.notices import OrderNotice, PositionNotice
from binance_monitor.notify.formatting import (
    format_account_down,
    format_account_recovered,
    format_order,
    format_position,
    pushover_text,
)

log = logging.getLogger(__name__)

TELEGRAM_MAX_CHARS = 4096
BATCH_SEPARATOR = "\n\n"


def telegram_length(text: str) -> int:
    """Telegram counts message length in UTF-16 code units (emoji count as two)."""
    return len(text.encode("utf-16-le")) // 2


class TextPublisher(Protocol):
    async def send(self, text: str, *, disable_notification: bool = False) -> int: ...


class Broadcaster(Protocol):
    async def broadcast(self, title: str, message: str) -> None: ...


class Notifier:
    def __init__(
        self,
        publisher: TextPublisher,
        broadcaster: Broadcaster,
        symbol_info: Callable[[str], SymbolInfo],
        on_state_changed: Callable[[], None],
        *,
        max_message_chars: int = TELEGRAM_MAX_CHARS,
    ) -> None:
        self._publisher = publisher
        self._broadcaster = broadcaster
        self._info = symbol_info
        self._on_state_changed = on_state_changed
        self._max_chars = max_message_chars
        self._texts: asyncio.Queue[str] = asyncio.Queue()
        self._pushes: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self._carry: str | None = None  # dequeued text that did not fit the previous batch

    # ------------------------------------------------------------------ EventSink

    async def order_event(self, notice: OrderNotice) -> None:
        self._texts.put_nowait(format_order(notice, self._info(notice.order.symbol)))

    async def position_event(self, notice: PositionNotice) -> None:
        info = self._info(notice.position.symbol)
        self._texts.put_nowait(format_position(notice, info))
        self._pushes.put_nowait(pushover_text(notice, info))

    async def account_down(self, account: str, error: str) -> None:
        self._texts.put_nowait(format_account_down(account, error))

    async def account_recovered(self, account: str) -> None:
        self._texts.put_nowait(format_account_recovered(account))

    def state_changed(self) -> None:
        self._on_state_changed()

    # ------------------------------------------------------------------ delivery

    async def run(self) -> None:
        """Deliver queued notifications until cancelled.

        Telegram and Pushover have separate workers, so a Telegram flood-control sleep never
        delays a Pushover alert.
        """
        await asyncio.gather(self._telegram_worker(), self._pushover_worker())

    async def drain(self, max_wait: float) -> bool:
        """Wait (at most ``max_wait`` s) until everything queued so far has been delivered."""
        try:
            await asyncio.wait_for(
                asyncio.gather(self._texts.join(), self._pushes.join()), max_wait
            )
            return True
        except TimeoutError:
            pending = self._texts.qsize() + self._pushes.qsize() + (self._carry is not None)
            log.warning("shutting down with %d undelivered notification(s)", pending)
            return False

    def _next_batch(self, first: str) -> list[str]:
        """``first`` plus whatever is already queued, while it fits one Telegram message.

        Joining happens only at message boundaries, so every part stays valid HTML. A single
        text longer than the limit is sent on its own (as before).
        """
        parts = [first]
        size = telegram_length(first)
        sep = telegram_length(BATCH_SEPARATOR)
        while not self._texts.empty():
            text = self._texts.get_nowait()
            length = telegram_length(text)
            if size + sep + length > self._max_chars:
                self._carry = text
                break
            parts.append(text)
            size += sep + length
        return parts

    async def _telegram_worker(self) -> None:
        while True:
            if self._carry is not None:
                first, self._carry = self._carry, None
            else:
                first = await self._texts.get()
            parts = self._next_batch(first)
            try:
                await self._publisher.send(BATCH_SEPARATOR.join(parts))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("failed to post to Telegram (%d event(s) lost)", len(parts))
            for _ in parts:
                self._texts.task_done()

    async def _pushover_worker(self) -> None:
        while True:
            title, message = await self._pushes.get()
            try:
                await self._broadcaster.broadcast(title, message)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Pushover broadcast failed")
            finally:
                self._pushes.task_done()
