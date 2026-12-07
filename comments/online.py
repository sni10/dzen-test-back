"""How many people are on the site now: everyone with an open WebSocket, several tabs of one person count once.

Each process has its own sockets, so the people are in one Redis sorted set (who -> last seen). Every few seconds
each process marks its people as seen, drops those nobody has marked lately and tells the number to its own sockets
if it changed. Nobody is removed on disconnect: they expire. So reloading the page does not make the number jump,
and a killed process leaves no ghosts.
"""
import asyncio
import logging
import time

import redis.asyncio
from django.conf import settings

from .viewer import Viewer

logger = logging.getLogger(__name__)

KEY = 'comments:online'
INTERVAL = 3  # seconds between the updates: also how late the number may be when someone comes
TTL = 15  # seconds after the last mark: how late it may be when someone leaves


def person(viewer: Viewer, channel_name: str) -> str:
    if viewer.user_id is not None:
        return f'user:{viewer.user_id}'
    if viewer.guest_key is not None:
        return f'guest:{viewer.guest_key}'
    return channel_name  # no cookie: every tab is a person


class OnlineCounter:
    """The sockets of this process. The background task runs only while there are any."""

    def __init__(self):
        self.people: dict = {}  # consumer -> person
        self.told: dict = {}  # consumer -> the number it has
        self.task: asyncio.Task | None = None

    def join(self, consumer, who: str) -> None:
        self.people[consumer] = who
        if self.task is None:
            self.task = asyncio.create_task(self._run())

    def leave(self, consumer) -> None:
        self.people.pop(consumer, None)
        self.told.pop(consumer, None)
        if not self.people and self.task is not None:
            self.task.cancel()
            self.task = None

    async def _run(self) -> None:
        async with redis.asyncio.from_url(settings.REDIS_URL) as client:
            while True:
                await asyncio.sleep(INTERVAL)
                try:
                    await self._update(client)
                except Exception:
                    logger.exception('The online counter was not updated')  # the next round tries again

    async def _update(self, client) -> None:
        now = time.time()
        async with client.pipeline() as pipe:
            pipe.zadd(KEY, dict.fromkeys(self.people.values(), now))
            pipe.zremrangebyscore(KEY, '-inf', now - TTL)
            pipe.zcard(KEY)
            pipe.expire(KEY, TTL)
            count = (await pipe.execute())[2]
        await asyncio.gather(*(self._tell(c, count) for c in list(self.people) if self.told.get(c) != count))

    async def _tell(self, consumer, count: int) -> None:
        try:
            async with asyncio.timeout(INTERVAL):  # a stuck client must not hold up the others
                await consumer.send_json({'type': 'online', 'count': count})
        except Exception:
            return  # closing, or too slow: the next round tries again
        if consumer in self.people:
            self.told[consumer] = count


online = OnlineCounter()
