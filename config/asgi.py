"""ASGI entry point (granian): Django over HTTP. The live sockets are held by Centrifugo, not here."""
import asyncio
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

django_application = get_asgi_application()

from granian.utils.proxies import wrap_asgi_with_proxy_headers  # noqa: E402


class HttpLimit:
    """At most `limit` HTTP requests at work per process (HTTP_CONCURRENCY, default 10: the best p95 in the load test).
    The rest wait their turn, and get 503 only after `wait` seconds."""

    def __init__(self, app, limit: int, wait: float):
        self.app, self.wait = app, wait
        self.slots = asyncio.Semaphore(limit)

    async def __call__(self, scope, receive, send):
        try:
            await asyncio.wait_for(self.slots.acquire(), self.wait)
        except TimeoutError:
            await send({'type': 'http.response.start', 'status': 503,
                        'headers': [(b'content-type', b'text/plain'), (b'retry-after', b'1')]})
            await send({'type': 'http.response.body', 'body': b'Too busy, try again'})
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self.slots.release()


routes = HttpLimit(django_application, limit=int(os.environ.get('HTTP_CONCURRENCY', 10)), wait=10)

# The visitor's address from Caddy's X-Forwarded-For (rate limits are per IP). Port 8000 is reachable
# only by Caddy (not published in production), so the header is trusted from anyone who reaches it
proxied = wrap_asgi_with_proxy_headers(routes, trusted_hosts='*')


async def application(scope, receive, send):
    # granian's wrapper is a plain function returning a coroutine; ASGI tools would take it for an old ASGI 2 app
    await proxied(scope, receive, send)
