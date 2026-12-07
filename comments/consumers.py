import os
from collections import Counter
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from accounts.tokens import user_from_token
from common.guest import COOKIE_NAME, parse_guest_key

from .live import groups_for_viewer
from .online import online, person
from .viewer import Viewer


def viewer_from_scope(scope) -> Viewer:
    """The same identity as for HTTP. Browsers cannot set headers on a WebSocket, so the access token comes
    as ?token=; the guest is known by the cookie."""
    token = parse_qs(scope.get('query_string', b'').decode()).get('token', [None])[0]
    guest_key = parse_guest_key(scope.get('cookies', {}).get(COOKIE_NAME))
    return Viewer.of(user_from_token(token), guest_key)


# Open sockets per process: each takes ~70 KB of the app's memory, and without a cap a script opening tens of
# thousands of them gets the app OOM-killed. 500 x 4 processes = 2000 sockets, ~140 MB. Over a cap the handshake is
# refused (403), so the SPA's reconnect backs off instead of retrying every second.
# ponytail: per-process counts, so with 4 processes an IP gets up to 4x WS_MAX_PER_IP; a shared count in Redis if
# that ever matters. A big NAT (an office) shares one IP: raise WS_MAX_PER_IP then.
MAX_SOCKETS = int(os.environ.get('WS_MAX_PER_PROCESS', 500))
MAX_PER_IP = int(os.environ.get('WS_MAX_PER_IP', 10))
open_by_ip: Counter[str] = Counter()


class CommentsConsumer(AsyncJsonWebsocketConsumer):
    """`/ws/comments/`: server push only. Events: see live.py (comments) and online.py (people on the site)."""

    counted_ip: str | None = None

    async def connect(self):
        ip = (self.scope.get('client') or ('',))[0]  # the real one: uvicorn --proxy-headers, behind Caddy
        if open_by_ip.total() >= MAX_SOCKETS or open_by_ip[ip] >= MAX_PER_IP:
            await self.close()  # before accept: the handshake is refused
            return
        open_by_ip[ip] += 1  # counted before the first await: a burst of handshakes cannot slip past the cap
        self.counted_ip = ip
        try:
            viewer = await database_sync_to_async(viewer_from_scope)(self.scope)
            self.live_groups = groups_for_viewer(viewer)
            for group in self.live_groups:
                await self.channel_layer.group_add(group, self.channel_name)
            await self.accept()
            online.join(self, person(viewer, self.channel_name))
        except BaseException:
            self.uncount()
            raise

    def uncount(self):
        if self.counted_ip is not None:
            open_by_ip[self.counted_ip] -= 1
            if not open_by_ip[self.counted_ip]:
                del open_by_ip[self.counted_ip]
            self.counted_ip = None

    async def disconnect(self, code):
        self.uncount()
        online.leave(self)
        for group in getattr(self, 'live_groups', []):
            await self.channel_layer.group_discard(group, self.channel_name)

    async def receive_json(self, content, **kwargs):
        pass  # ponytail: nothing to receive yet; the SPA writes through REST / GraphQL

    async def live_event(self, message):
        await self.send_json(message['payload'])
