"""Live updates: who receives which event, the event payloads and the sender.

The sockets are held by Centrifugo (a separate server in Go), not by the app: the app publishes each event once
over Centrifugo's HTTP API and Centrifugo fans it out. A browser connects with a token from /api/live/token/ that
lists the channels it may receive; it cannot subscribe to anything else.

Payloads use the same field names as the GraphQL `Comment` type, so the SPA handles both the same way.
Visibility follows `visible_to`: a shadowed comment goes only to its author and to moderators.
"""
import logging
import time
import urllib.request
from typing import Protocol

import jwt
import orjson
from django.conf import settings

from .models import Attachment, Comment
from .viewer import Viewer

logger = logging.getLogger(__name__)

TOKEN_TTL = 600  # s; the client asks for a new token before it expires (centrifuge-js does it itself)

PUBLIC = 'comments'
MODERATORS = 'comments.moderators'


def author_group(user_id: int | None = None, guest_key=None) -> str | None:
    if user_id is not None:
        return f'comments.user.{user_id}'
    if guest_key is not None:
        return f'comments.guest.{guest_key}'
    return None


def groups_for_viewer(viewer: Viewer) -> list[str]:
    """Channels a connection receives: everyone gets public events, plus own shadowed ones, moderators all."""
    groups = [PUBLIC]
    if viewer.is_moderator:
        groups.append(MODERATORS)
    if own := author_group(viewer.user_id, viewer.guest_key):
        groups.append(own)
    return groups


def groups_for_comment(comment: Comment) -> list[str]:
    if not comment.is_shadowed:
        return [PUBLIC]
    own = author_group(comment.user_id) if comment.user_id else author_group(guest_key=comment.guest_key)
    return [MODERATORS] + ([own] if own else [])


def attachment_payload(attachment: Attachment) -> dict:
    return {
        'id': str(attachment.pk),
        'kind': attachment.kind,
        'url': attachment.file.url,
        'originalName': attachment.original_name,
        'size': attachment.size,
        'width': attachment.width,
        'height': attachment.height,
        'status': attachment.status,
    }


def comment_payload(comment: Comment) -> dict:
    parent = comment.parent
    return {
        'id': str(comment.pk),
        'userName': comment.user_name,
        'email': comment.email,
        'homePage': comment.home_page,
        'text': '' if comment.is_ufo else comment.text,  # the hidden text never leaves the server
        'isUfo': comment.is_ufo,
        'byModerator': comment.by_moderator,
        'score': comment.score,
        'repliesCount': comment.replies_count,
        'depth': comment.depth,
        'createdAt': comment.created_at.isoformat(),
        'parentId': str(comment.parent_id) if comment.parent_id else None,
        'rootId': str(comment.root_id) if comment.root_id else None,
        'parent': {'id': str(parent.pk), 'userName': parent.user_name,
                   'text': '' if parent.is_ufo else parent.text} if parent else None,
        'attachments': [] if comment.is_ufo else [attachment_payload(a) for a in comment.attachments.all()],
        'replies': {'items': [], 'hasMore': False, 'endCursor': None},
    }


class Notifier(Protocol):
    def comment_created(self, comment: Comment) -> None: ...

    def attachment_updated(self, attachment: Attachment) -> None: ...

    def score_changed(self, comment: Comment) -> None: ...

    def comment_updated(self, comment: Comment) -> None: ...


def connection_token(viewer: Viewer) -> str:
    """A Centrifugo connection token: who it is (`sub`, one connection limit per person) and the channels it gets."""
    if viewer.user_id is not None:
        sub = f'user:{viewer.user_id}'
    else:
        sub = f'guest:{viewer.guest_key}' if viewer.guest_key else ''
    claims = {'sub': sub, 'exp': int(time.time()) + TOKEN_TTL, 'channels': groups_for_viewer(viewer)}
    return jwt.encode(claims, settings.CENTRIFUGO_TOKEN_SECRET, algorithm='HS256')


class CentrifugoNotifier:
    """Publishes events to Centrifugo: from the web process and from Celery workers alike."""

    def comment_created(self, comment: Comment) -> None:
        self._send(groups_for_comment(comment), {'type': 'comment.created', 'comment': comment_payload(comment)})

    def attachment_updated(self, attachment: Attachment) -> None:
        comment = attachment.comment
        payload = {
            'type': 'attachment.updated',
            'commentId': str(comment.pk),
            'attachment': attachment_payload(attachment),
        }
        self._send(groups_for_comment(comment), payload)

    def comment_updated(self, comment: Comment) -> None:
        """Hidden by a moderator or restored: every open page swaps the card."""
        self._send(groups_for_comment(comment), {'type': 'comment.updated', 'comment': comment_payload(comment)})

    def score_changed(self, comment: Comment) -> None:
        score = Comment.objects.values_list('score', flat=True).get(pk=comment.pk)  # after the commit
        self._send(groups_for_comment(comment), {'type': 'comment.score', 'commentId': str(comment.pk),
                                                 'score': score})

    @staticmethod
    def _send(channels: list[str], payload: dict) -> None:
        """One request per event, whatever the number of sockets. A failed broadcast must not fail the request or
        the task: clients catch up on reconnect."""
        request = urllib.request.Request(
            f'{settings.CENTRIFUGO_URL}/api/broadcast',
            data=orjson.dumps({'channels': channels, 'data': payload}),
            headers={'Content-Type': 'application/json', 'X-API-Key': settings.CENTRIFUGO_API_KEY},
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                response.read()
        except Exception:
            logger.exception('Live event %s was not sent', payload['type'])
