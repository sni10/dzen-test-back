"""ASGI entry point (granian): HTTP goes to Django, WebSocket to Channels."""
import asyncio
import os

from django.core.asgi import get_asgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

django_application = get_asgi_application()  # set up Django before importing code that uses models

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from channels.security.websocket import AllowedHostsOriginValidator  # noqa: E402
from channels.sessions import CookieMiddleware  # noqa: E402
from django.urls import path  # noqa: E402
from granian.utils.proxies import wrap_asgi_with_proxy_headers  # noqa: E402

from comments.consumers import CommentsConsumer  # noqa: E402

websocket_urlpatterns = [path('ws/comments/', CommentsConsumer.as_asgi())]


class HttpLimit:
    """At most `limit` HTTP requests at work per process (HTTP_CONCURRENCY, default 10: the best p95 in the load test).
    The rest wait their turn, and get 503 only after `wait` seconds. Open WebSockets are not counted: every open tab
    holds one, and uvicorn's --limit-concurrency counted them, so 140 open tabs answered 503 to everything."""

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


routes = ProtocolTypeRouter({
    'http': HttpLimit(django_application, limit=int(os.environ.get('HTTP_CONCURRENCY', 10)), wait=10),
    # Origin must be one of ALLOWED_HOSTS: another site cannot open a socket with the visitor's cookies.
    # Identity: the JWT in ?token= or the guest cookie (no session auth, as for the API).
    'websocket': AllowedHostsOriginValidator(CookieMiddleware(URLRouter(websocket_urlpatterns))),
})

# The visitor's address from Caddy's X-Forwarded-For (rate limits and socket caps are per IP). Port 8000 is reachable
# only by Caddy (not published in production), so the header is trusted from anyone who reaches it
proxied = wrap_asgi_with_proxy_headers(routes, trusted_hosts='*')


async def application(scope, receive, send):
    # granian's wrapper is a plain function returning a coroutine; ASGI tools would take it for an old ASGI 2 app
    await proxied(scope, receive, send)
