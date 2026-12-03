import asyncio
from unittest import IsolatedAsyncioTestCase, mock

from django.core.handlers.asgi import ASGIHandler

from config.asgi import HttpLimit, django_application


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


class QueuedDisconnectTests(IsolatedAsyncioTestCase):
    async def test_a_request_dropped_while_queued_is_not_run(self):
        """The client left while waiting for a slot: Django sees http.disconnect and never runs the view."""
        limit = HttpLimit(django_application, limit=1, wait=1)
        await limit.slots.acquire()  # the only slot is busy
        sent = []

        async def receive():
            return {'type': 'http.disconnect'}  # what the server answers once the client is gone

        async def send(message):
            sent.append(message)

        scope = {'type': 'http', 'method': 'GET', 'path': '/api/health/', 'query_string': b'', 'headers': [],
                 'server': ('testserver', 80), 'client': ('127.0.0.1', 1), 'scheme': 'http', 'root_path': '',
                 'asgi': {'version': '3.0'}, 'http_version': '1.1'}
        with mock.patch.object(ASGIHandler, 'get_response_async') as view:
            waiting = asyncio.create_task(limit(scope, receive, send))
            await asyncio.sleep(0.05)
            limit.slots.release()  # the slot frees up, the dropped request takes it
            await waiting

        view.assert_not_called()
        self.assertEqual(sent, [])
        self.assertFalse(limit.slots.locked())  # and gives it back
