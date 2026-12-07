"""Web Push: notifications of replies that reach a phone even when its browser is asleep.

The browser gives us an address at its own push service (Google, Mozilla, Microsoft, Apple) and a key to encrypt for;
we send there, the service wakes the browser. The WebSocket cannot do that: a phone freezes a hidden browser.
"""
import hashlib
import hmac
import html
import json
import logging
from email.utils import parseaddr
from functools import cache
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.conf import settings
from django.utils.html import strip_tags
from py_vapid import Vapid02, b64urlencode
from pywebpush import WebPushException, webpush

from .models import Comment, PushSubscription

logger = logging.getLogger(__name__)

# The address comes from the client and our server sends requests to it: only the real push services, or anyone could
# make the server call hosts of its own network
PUSH_HOSTS = ('fcm.googleapis.com', 'push.services.mozilla.com', 'notify.windows.com', 'push.apple.com')
MAX_DEVICES = 10  # per person, the latest ones
TTL = 24 * 60 * 60  # how long the push service keeps it for a phone that is off
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def is_push_service(url: str) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = parts.hostname or ''
    return (parts.scheme == 'https' and port in (None, 443) and parts.username is None
            and any(host == known or host.endswith(f'.{known}') for known in PUSH_HOSTS))


@cache
def vapid() -> Vapid02:
    """The key that signs our pushes. Derived from SECRET_KEY: nothing more to generate and keep on the server.
    After a change of SECRET_KEY browsers subscribe again on the next visit (the SPA compares the public key)."""
    digest = hmac.digest(settings.SECRET_KEY.encode(), b'web-push-vapid', hashlib.sha256)
    secret = int.from_bytes(digest) % (P256_ORDER - 1) + 1
    return Vapid02(private_key=ec.derive_private_key(secret, ec.SECP256R1()))


def public_key() -> str:
    return b64urlencode(vapid().public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))


def devices_to_notify(reply: Comment) -> list[PushSubscription]:
    """Devices of the author of the parent comment; none for a hidden reply or a reply to oneself."""
    parent = reply.parent
    if parent is None or reply.is_shadowed or reply.is_ufo:
        return []
    if parent.user_id is not None:
        if reply.user_id == parent.user_id:
            return []
        owner = {'user_id': parent.user_id}
    elif parent.guest_key is not None:
        if reply.guest_key == parent.guest_key:
            return []
        owner = {'guest_key': parent.guest_key}
    else:
        return []
    return list(PushSubscription.objects.filter(**owner).order_by('-pk')[:MAX_DEVICES])


def send_reply(reply: Comment) -> None:
    devices = devices_to_notify(reply)
    if not devices:
        return
    payload = json.dumps({
        'title': f'{reply.user_name} replied to you',
        'body': html.unescape(strip_tags(reply.text))[:200],
        'tag': f'reply-{reply.pk}',
        'url': f'/c/{reply.pk}',
    })
    for device in devices:
        try:
            webpush(
                {'endpoint': device.endpoint, 'keys': {'p256dh': device.p256dh, 'auth': device.auth}},
                payload,
                vapid_private_key=vapid(),
                vapid_claims={'sub': f'mailto:{parseaddr(settings.DEFAULT_FROM_EMAIL)[1]}'},
                ttl=TTL,
                headers={'Urgency': 'high'},  # wakes a sleeping phone
                timeout=10,
            )
        except WebPushException as error:
            if error.response is not None and error.response.status_code in (404, 410):
                device.delete()  # unsubscribed, or the browser is gone
            else:
                logger.warning('Push to device %s failed: %s', device.pk, error)
        except Exception:
            logger.exception('Push to device %s failed', device.pk)  # the other devices still get it
