"""User commands (private chat): Pushover subscription."""

from __future__ import annotations

import logging
from typing import Protocol

from aiogram.types import Message

from binance_monitor.bot.filters import parse_args, user_id_of
from binance_monitor.db.repositories import SubscriberRepository
from binance_monitor.notify.pushover import PushoverResult

log = logging.getLogger(__name__)

HELP_TEXT = (
    "Binance monitor bot\n\n"
    "/subscribe <pushover_user_key> — get a Pushover push when a position opens or closes\n"
    "/unsubscribe — stop the pushes\n"
    "/test-push — send a test Pushover notification to your device\n"
    "/help — this text\n\n"
    "Orders and positions are posted in the group topic."
)

ADMIN_HELP_TEXT = (
    "\n\nAdmin commands:\n"
    "/add-account <name> <api_key> <secret> — start monitoring a Binance account\n"
    "/accounts — list accounts and their status\n"
    "/remove-account <name> — stop monitoring and delete an account\n"
    "/users — list Pushover subscribers"
)

TEST_PUSH_TITLE = "Binance monitor: test"
TEST_PUSH_MESSAGE = "This is a test notification. Your Pushover subscription works."


class PushoverGateway(Protocol):
    async def validate(self, user_key: str) -> PushoverResult: ...
    async def send(self, user_key: str, title: str, message: str) -> PushoverResult: ...


class UserHandlers:
    def __init__(
        self,
        *,
        subscribers: SubscriberRepository,
        pushover: PushoverGateway,
        admin_ids: set[int],
    ) -> None:
        self._subscribers = subscribers
        self._pushover = pushover
        self._admin_ids = admin_ids

    async def start(self, message: Message) -> None:
        """/start and /help: admin commands are listed for admins only."""
        text = HELP_TEXT
        if user_id_of(message) in self._admin_ids:
            text += ADMIN_HELP_TEXT
        await message.answer(text)

    async def subscribe(self, message: Message) -> None:
        user_id = user_id_of(message)
        args = parse_args(message.text)
        if user_id is None or len(args) != 1:
            await message.answer("Usage: /subscribe <your Pushover user key>")
            return
        result = await self._pushover.validate(args[0])
        if result is PushoverResult.INVALID_USER:
            await message.answer("❌ Pushover says this user key is not valid. Nothing saved.")
            return
        if result is PushoverResult.ERROR:
            await message.answer(
                "⚠️ Could not validate the key with Pushover right now. Try again later."
            )
            return
        await self._subscribers.upsert(user_id, args[0])
        log.info("user %s subscribed to Pushover", user_id)
        await message.answer("✅ Subscribed. You will get a push when a position opens or closes.")

    async def unsubscribe(self, message: Message) -> None:
        user_id = user_id_of(message)
        if user_id is not None:
            await self._subscribers.remove(user_id)
        await message.answer("✅ Unsubscribed. You will no longer receive pushes.")

    async def test_push(self, message: Message) -> None:
        user_id = user_id_of(message)
        subscriber = await self._subscribers.get(user_id) if user_id is not None else None
        if subscriber is None:
            await message.answer("You are not subscribed to Pushover. Use /subscribe first.")
            return
        if not subscriber.active:
            await message.answer(
                "Your Pushover subscription is inactive (Pushover rejected your key). "
                "Use /subscribe <your Pushover user key> to subscribe again."
            )
            return
        result = await self._pushover.send(
            subscriber.pushover_key, TEST_PUSH_TITLE, TEST_PUSH_MESSAGE
        )
        if result is PushoverResult.OK:
            await message.answer("✅ Test notification sent.")
        elif result is PushoverResult.INVALID_USER:
            await self._subscribers.mark_inactive(subscriber.telegram_user_id)
            await message.answer(
                "❌ Pushover says your user key is not valid, so the subscription was "
                "deactivated. Use /subscribe <your Pushover user key> to subscribe again."
            )
        else:
            await message.answer("⚠️ Could not send the notification via Pushover. Try again later.")
