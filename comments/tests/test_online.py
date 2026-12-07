import asyncio
import time
import uuid
from unittest import mock

import redis
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.test import SimpleTestCase, TransactionTestCase

from comments import online
from comments.viewer import Viewer
from common.guest import COOKIE_NAME
from config.asgi import application


class PersonTests(SimpleTestCase):
    def test_account_then_guest_cookie_then_the_tab(self):
        key = uuid.uuid4()
        self.assertEqual(online.person(Viewer(user_id=5), 'tab'), 'user:5')
        self.assertEqual(online.person(Viewer(guest_key=key), 'tab'), f'guest:{key}')
        self.assertEqual(online.person(Viewer(), 'tab'), 'tab')


class OnlineTests(TransactionTestCase):
    """Through the real ASGI application and Redis, with a key of its own and a fast clock."""

    def setUp(self):
        self.key = f'test-online-{uuid.uuid4().hex}'
        self.redis = redis.Redis.from_url(settings.REDIS_URL)
        self.addCleanup(self.redis.close)
        self.addCleanup(self.redis.delete, self.key)
        for name, value in {'KEY': self.key, 'INTERVAL': 0.1, 'TTL': 1}.items():
            patcher = mock.patch.object(online, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def open(self, guest_key):
        headers = [(b'origin', b'http://testserver'), (b'cookie', f'{COOKIE_NAME}={guest_key}'.encode())]
        tab = WebsocketCommunicator(application, '/ws/comments/', headers=headers)
        connected, _ = await tab.connect()
        self.assertTrue(connected)
        return tab

    async def assertOnline(self, tab, count):
        self.assertEqual(await tab.receive_json_from(timeout=3), {'type': 'online', 'count': count})

    async def test_counts_people_not_tabs_and_tells_only_changes(self):
        anna = uuid.uuid4()
        first = await self.open(anna)
        await self.assertOnline(first, 1)

        second = await self.open(anna)  # another tab of the same person
        await self.assertOnline(second, 1)
        self.assertTrue(await first.receive_nothing(timeout=0.3))

        boris = await self.open(uuid.uuid4())
        for tab in (first, second, boris):
            await self.assertOnline(tab, 2)

        await boris.disconnect()
        await self.assertOnline(first, 1)
        await first.disconnect()
        await second.disconnect()
        self.assertIsNone(online.online.task)  # nobody left: nothing runs
        self.assertEqual((online.online.people, online.online.told), ({}, {}))

    async def test_counts_other_processes_and_forgets_a_dead_one(self):
        now = time.time()
        self.redis.zadd(self.key, {'user:1': now + 1, 'user:2': now - 60})  # another process: alive, long dead

        tab = await self.open(uuid.uuid4())
        await self.assertOnline(tab, 2)
        await self.assertOnline(tab, 1)  # the other process stopped marking its people
        await tab.disconnect()

    async def test_a_redis_failure_does_not_stop_the_counter(self):
        update = online.OnlineCounter._update
        calls = 0

        async def flaky(self, client):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ConnectionError
            await update(self, client)

        with mock.patch.object(online.OnlineCounter, '_update', flaky), self.assertLogs('comments.online', 'ERROR'):
            tab = await self.open(uuid.uuid4())
            await self.assertOnline(tab, 1)
            await tab.disconnect()

    async def test_a_stuck_client_does_not_hold_up_the_others(self):
        counter = online.OnlineCounter()
        stuck, fine = mock.Mock(), mock.AsyncMock()
        stuck.send_json = lambda payload: asyncio.sleep(60)
        counter.join(stuck, 'a')
        counter.join(fine, 'b')
        await asyncio.sleep(0.5)
        fine.send_json.assert_awaited_once_with({'type': 'online', 'count': 2})
        self.assertNotIn(stuck, counter.told)
        counter.leave(stuck)
        counter.leave(fine)
