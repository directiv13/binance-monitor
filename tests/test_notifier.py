import asyncio
from collections.abc import AsyncIterator, Callable

import pytest

from binance_monitor.binance.models import SymbolInfo
from binance_monitor.monitor.notices import PositionNotice
from binance_monitor.notify.notifier import BATCH_SEPARATOR, Notifier, telegram_length

from .conftest import pos


def info(symbol: str) -> SymbolInfo:
    return SymbolInfo(symbol, symbol.removesuffix("USDT"), "USDT", 2, 3)


class BlockingPublisher:
    """Records sends; each send waits for ``gate`` (set by default)."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.started: list[str] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.fail_next = 0

    async def send(self, text: str, *, disable_notification: bool = False) -> int:
        self.started.append(text)
        await self.gate.wait()
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("telegram is down")
        self.sent.append(text)
        return len(self.sent)


class RecordingBroadcaster:
    def __init__(self) -> None:
        self.pushes: list[tuple[str, str]] = []

    async def broadcast(self, title: str, message: str) -> None:
        self.pushes.append((title, message))


async def until(cond: Callable[[], bool]) -> None:
    for _ in range(200):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


@pytest.fixture
def pub() -> BlockingPublisher:
    return BlockingPublisher()


@pytest.fixture
def bc() -> RecordingBroadcaster:
    return RecordingBroadcaster()


def make(pub: BlockingPublisher, bc: RecordingBroadcaster, max_chars: int = 4096) -> Notifier:
    return Notifier(pub, bc, info, lambda: None, max_message_chars=max_chars)


@pytest.fixture
async def running(pub: BlockingPublisher, bc: RecordingBroadcaster) -> AsyncIterator[Notifier]:
    notifier = make(pub, bc)
    task = asyncio.create_task(notifier.run())
    yield notifier
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_sink_returns_immediately_while_telegram_is_blocked(
    running: Notifier, pub: BlockingPublisher, bc: RecordingBroadcaster
) -> None:
    pub.gate.clear()  # e.g. a 40 s flood-control sleep
    await running.account_down("main", "boom")
    await until(lambda: len(pub.started) == 1)
    # The stream reader must not wait for Telegram:
    await asyncio.wait_for(running.account_recovered("main"), 0.1)
    await asyncio.wait_for(running.position_event(PositionNotice(True, "main", pos())), 0.1)
    # ...and Pushover is delivered even though Telegram is still blocked.
    await until(lambda: len(bc.pushes) == 1)
    assert pub.sent == []
    pub.gate.set()
    await until(lambda: len(pub.sent) == 2)


async def test_backlog_is_merged_in_order(running: Notifier, pub: BlockingPublisher) -> None:
    pub.gate.clear()
    await running.account_down("a1", "first")
    await until(lambda: len(pub.started) == 1)
    for name in ("a2", "a3", "a4"):
        await running.account_recovered(name)
    pub.gate.set()
    await until(lambda: len(pub.sent) == 2)
    assert "a1" in pub.sent[0]
    parts = pub.sent[1].split(BATCH_SEPARATOR)
    assert [p.count(n) for p, n in zip(parts, ("a2", "a3", "a4"), strict=True)] == [1, 1, 1]
    assert await running.drain(1) is True


async def test_batches_never_exceed_the_limit(
    pub: BlockingPublisher, bc: RecordingBroadcaster
) -> None:
    probe = make(pub, bc)
    await probe.account_recovered("x")
    one = telegram_length(probe._texts.get_nowait())
    limit = 2 * one + telegram_length(BATCH_SEPARATOR)  # exactly two texts fit
    notifier = make(pub, bc, max_chars=limit)
    for _ in range(5):
        await notifier.account_recovered("x")
    task = asyncio.create_task(notifier.run())
    try:
        await until(lambda: len(pub.sent) == 3)
        assert [s.count(BATCH_SEPARATOR) + 1 for s in pub.sent] == [2, 2, 1]
        assert all(telegram_length(s) <= limit for s in pub.sent)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_failed_send_is_logged_and_worker_continues(
    running: Notifier, pub: BlockingPublisher, caplog: pytest.LogCaptureFixture
) -> None:
    pub.fail_next = 1
    await running.account_down("a1", "x")
    await until(lambda: len(pub.started) == 1)
    await running.account_recovered("a2")
    await until(lambda: len(pub.sent) == 1)
    assert "a2" in pub.sent[0]
    assert "failed to post to Telegram" in caplog.text
    assert await running.drain(1) is True


async def test_drain_times_out_when_telegram_is_stuck(
    running: Notifier, pub: BlockingPublisher
) -> None:
    pub.gate.clear()
    await running.account_down("a1", "x")
    assert await running.drain(0.05) is False


def test_telegram_length_counts_utf16_units() -> None:
    assert telegram_length("abc") == 3
    assert telegram_length("🟢") == 2
