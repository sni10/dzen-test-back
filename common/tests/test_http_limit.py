import asyncio
from unittest import IsolatedAsyncioTestCase

from config.asgi import HttpLimit


class HttpLimitTests(IsolatedAsyncioTestCase):
    async def test_waits_for_a_slot_then_503(self):
        release = asyncio.Event()

        async def app(scope, receive, send):
            await release.wait()
            await send({'type': 'http.response.start', 'status': 200})

        limit = HttpLimit(app, limit=1, wait=0.2)
        sent = []

        async def call():
            await limit({'type': 'http'}, None, lambda message: asyncio.sleep(0, sent.append(message)))

        busy = asyncio.create_task(call())  # takes the only slot
        await asyncio.sleep(0)
        waiting = asyncio.create_task(call())  # waits its turn...
        await asyncio.sleep(0.05)
        release.set()  # ...and gets it when the first one is done
        await asyncio.gather(busy, waiting)
        self.assertEqual([m['status'] for m in sent if 'status' in m], [200, 200])

        release.clear()
        busy = asyncio.create_task(call())
        await asyncio.sleep(0)
        await call()  # nobody frees the slot within `wait`: 503
        self.assertEqual(sent[-2]['status'], 503)
        release.set()
        await busy
        await call()  # the slot is free again
        self.assertEqual(sent[-1]['status'], 200)
