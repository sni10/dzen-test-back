from django.core.handlers.asgi import ASGIHandler
from django.test import SimpleTestCase, TestCase, override_settings

from common.guest import COOKIE_NAME


class AsyncMiddlewareTests(SimpleTestCase):
    @override_settings(DEBUG=True)  # Django logs the wrapping in DEBUG only
    def test_no_middleware_sends_requests_to_a_thread(self):
        # Django logs every sync middleware it has to wrap for ASGI: each one is a thread hop per request
        with self.assertNoLogs('django.request', 'DEBUG'):
            ASGIHandler()


class GuestCookieTests(TestCase):
    async def test_issued_once_under_asgi(self):
        first = await self.async_client.get('/api/no-such-page/')
        key = first.cookies[COOKIE_NAME].value

        self.async_client.cookies[COOKIE_NAME] = key
        again = await self.async_client.get('/api/no-such-page/')

        self.assertNotIn(COOKIE_NAME, again.cookies)
