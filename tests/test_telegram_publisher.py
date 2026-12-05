from types import SimpleNamespace
from typing import Any, cast

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError

from binance_monitor.notify import telegram_publisher
from binance_monitor.notify.telegram_publisher import TelegramPublisher


class FlakyBot:
    """send_message fails with a network error ``failures`` times, then succeeds."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.calls += 1
        if self.failures:
            self.failures -= 1
            raise TelegramNetworkError(
                cast(Any, None), "HTTP Client says - ClientConnectorError: Connection reset"
            )
        return SimpleNamespace(message_id=77)


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telegram_publisher, "NETWORK_RETRY_BASE_SECONDS", 0.0)


async def test_send_retries_transient_network_errors(caplog: pytest.LogCaptureFixture) -> None:
    bot = FlakyBot(failures=2)
    publisher = TelegramPublisher(cast(Bot, bot), chat_id=1, topic_id=2)
    assert await publisher.send("hi") == 77
    assert bot.calls == 3
    assert caplog.text.count("Telegram network error, retrying") == 2


async def test_send_gives_up_after_last_attempt() -> None:
    bot = FlakyBot(failures=10)
    publisher = TelegramPublisher(cast(Bot, bot), chat_id=1, topic_id=2)
    with pytest.raises(TelegramNetworkError):
        await publisher.send("hi")
    assert bot.calls == 4
