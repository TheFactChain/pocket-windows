"""Telegram calls that survive its limits and our network.

A group allows about 20 messages a minute, and the whole bot about 30 a second; Telegram answers "retry after N seconds" when
the limit is hit, and the connection to it sometimes drops. Here every call to the support group waits for its turn, and a call
that fails with a limit or a network error is repeated a few times before the caller sees an error. What still fails is kept
by the outbox (shop/outbox.py) and sent later.
"""
import asyncio
import time
from collections import deque
from contextvars import ContextVar

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.methods import GetUpdates

DELAYS = (1, 4, 12)  # pauses before the repeats of a call that could not reach Telegram
MAX_WAIT = 60  # a limit longer than this is not waited for here: the outbox will try again
RETRY_IN_OUTBOX = ContextVar('retry_in_outbox', default=False)


class Resilient(BaseRequestMiddleware):
    def __init__(self, group_chat=0, per_minute=18, sleep=asyncio.sleep, clock=time.monotonic):
        self.group_chat, self.per_minute, self.sleep, self.clock = group_chat, per_minute, sleep, clock
        self.sent = deque()  # times of the latest calls to the group
        self.lock = asyncio.Lock()

    async def wait_turn(self):
        """At most per_minute calls to the group in any minute (Telegram's own limit is 20)."""
        async with self.lock:
            now = self.clock()
            while self.sent and now - self.sent[0] >= 60:
                self.sent.popleft()
            if len(self.sent) >= self.per_minute:
                await self.sleep(60 - (now - self.sent[0]) + 0.1)
                now = self.clock()
                while self.sent and now - self.sent[0] >= 60:
                    self.sent.popleft()
            self.sent.append(now)

    async def __call__(self, make_request, bot, method):
        if isinstance(method, GetUpdates) or RETRY_IN_OUTBOX.get():  # a queued key must recheck refunds before every attempt
            return await make_request(bot, method)
        if self.group_chat and getattr(method, 'chat_id', None) == self.group_chat:
            await self.wait_turn()
        for attempt in range(len(DELAYS) + 1):
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as error:
                if error.retry_after > MAX_WAIT or attempt == len(DELAYS):
                    raise
                await self.sleep(error.retry_after + 1)
            except (TelegramNetworkError, TelegramServerError):
                if attempt == len(DELAYS):
                    raise
                await self.sleep(DELAYS[attempt])
