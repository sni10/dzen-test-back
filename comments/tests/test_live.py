import uuid
from unittest import mock

import jwt
import orjson
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import User
from comments.live import (
    MODERATORS, PUBLIC, CentrifugoNotifier, comment_payload, groups_for_comment, groups_for_viewer,
)
from comments.markup import CommentMarkup
from comments.models import Attachment
from comments.services import Author, CommentService, NewComment
from comments.viewer import Viewer
from common.guest import COOKIE_NAME

from .factories import make_comment
from .test_attachments import MEDIA_ROOT, image_bytes
from .test_create import FakeCaptcha, RecordingNotifier


class GroupsTests(TestCase):
    def test_viewer_groups(self):
        key = uuid.uuid4()
        self.assertEqual(groups_for_viewer(Viewer()), [PUBLIC])
        self.assertEqual(groups_for_viewer(Viewer(guest_key=key)), [PUBLIC, f'comments.guest.{key}'])
        self.assertEqual(groups_for_viewer(Viewer(user_id=5, is_moderator=True)),
                         [PUBLIC, MODERATORS, 'comments.user.5'])

    def test_public_comment_goes_to_everyone(self):
        self.assertEqual(groups_for_comment(make_comment()), [PUBLIC])

    def test_shadowed_comment_goes_only_to_its_author_and_moderators(self):
        key = uuid.uuid4()
        user = User.objects.create_user('shadow', 's@example.com', 'a-long-password-1')

        self.assertEqual(groups_for_comment(make_comment(is_shadowed=True, guest_key=key)),
                         [MODERATORS, f'comments.guest.{key}'])
        self.assertEqual(groups_for_comment(make_comment(is_shadowed=True, user=user)),
                         [MODERATORS, f'comments.user.{user.pk}'])


@override_settings(MEDIA_ROOT=MEDIA_ROOT)
class PayloadTests(TestCase):
    def test_same_fields_as_the_graphql_comment(self):
        root = make_comment(text='Root')
        reply = make_comment(parent=root, text='Reply')
        attachment = Attachment(comment=reply, kind='image', original_name='a.png', size=1, status='processing')
        attachment.file.save('a.png', ContentFile(b'x'), save=False)
        attachment.save()

        payload = comment_payload(reply)

        self.assertEqual(payload['id'], str(reply.pk))
        self.assertEqual((payload['parentId'], payload['rootId']), (str(root.pk), str(root.pk)))
        self.assertEqual(payload['parent'], {'id': str(root.pk), 'userName': root.user_name, 'text': 'Root'})
        self.assertEqual(payload['attachments'][0]['status'], 'processing')
        self.assertEqual(payload['replies'], {'items': [], 'hasMore': False, 'endCursor': None})
        for private in ('ip', 'userAgent', 'guestKey', 'isShadowed'):
            self.assertNotIn(private, payload)

    def test_moderator_hidden_comment_has_no_attachments(self):
        comment = make_comment(is_ufo=True)
        Attachment.objects.create(comment=comment, kind='text', file='x.txt', original_name='x.txt', size=1)

        self.assertEqual(comment_payload(comment)['attachments'], [])


class ServiceNotifiesTests(TestCase):
    def test_created_comment_is_broadcast_after_commit(self):
        captcha, notifier = FakeCaptcha(), RecordingNotifier()
        service = CommentService(CommentMarkup(), captcha.service, lambda pk: None, notifier)
        data = NewComment(user_name='Anonym', email='a@example.com', text='Hi', captcha_key=captcha.new_key(),
                          captcha_answer='Ab3Cd')

        with self.captureOnCommitCallbacks() as callbacks:
            comment = service.create(data, Author())
            self.assertEqual(notifier.created, [])  # nothing before the commit
        for callback in callbacks:
            callback()

        self.assertEqual(notifier.created, [comment])


@override_settings(MEDIA_ROOT=MEDIA_ROOT)
class TaskNotifiesTests(TestCase):
    def test_processed_attachment_is_broadcast(self):
        from comments.tasks import process_attachment

        attachment = Attachment(comment=make_comment(), kind='image', original_name='a.jpg', size=1)
        attachment.file.save('a.jpg', ContentFile(image_bytes()), save=False)
        attachment.save()

        with mock.patch.object(CentrifugoNotifier, 'attachment_updated') as notified:
            process_attachment(attachment.pk)

        self.assertEqual(notified.call_args.args[0].status, 'ready')


class LiveTokenTests(TestCase):
    """The token is the only way onto the socket: Centrifugo trusts its channels list and refuses anything else."""

    def claims(self, response):
        self.assertEqual(response.status_code, 200)
        return jwt.decode(response.json()['token'], 'test-token-secret', algorithms=['HS256'])

    def setUp(self):
        cache.clear()  # throttle counters
        self.secrets = self.settings(CENTRIFUGO_TOKEN_SECRET='test-token-secret')
        self.secrets.enable()
        self.addCleanup(self.secrets.disable)

    def test_a_guest_gets_the_public_channel_and_its_own(self):
        key = uuid.uuid4()
        self.client.cookies[COOKIE_NAME] = str(key)

        claims = self.claims(self.client.get(reverse('live-token')))

        self.assertEqual(claims['sub'], f'guest:{key}')
        self.assertEqual(claims['channels'], [PUBLIC, f'comments.guest.{key}'])

    def test_a_user_by_the_bearer_token_and_a_moderator_gets_everything(self):
        user = User.objects.create_user('Mod', 'mod@example.com', 'a-long-password-1', role=User.Role.ADMIN)

        claims = self.claims(self.client.get(reverse('live-token'),
                                             headers={'Authorization': f'Bearer {AccessToken.for_user(user)}'}))

        self.assertEqual(claims['sub'], f'user:{user.pk}')
        self.assertEqual(claims['channels'], [PUBLIC, MODERATORS, f'comments.user.{user.pk}'])

    def test_an_expired_access_token_connects_as_the_guest(self):
        claims = self.claims(self.client.get(reverse('live-token'), headers={'Authorization': 'Bearer garbage'}))

        self.assertTrue(claims['sub'].startswith('guest:'))

    def test_rate_limited_per_ip(self):
        with mock.patch.dict('rest_framework.throttling.ScopedRateThrottle.THROTTLE_RATES', {'live_token': '2/min'}):
            codes = [self.client.get(reverse('live-token')).status_code for _ in range(3)]

        self.assertEqual(codes, [200, 200, 429])


@override_settings(CENTRIFUGO_URL='http://centrifugo.test', CENTRIFUGO_API_KEY='test-api-key')
class CentrifugoNotifierTests(TestCase):
    def test_one_broadcast_per_event_to_the_channels_that_may_see_it(self):
        key = uuid.uuid4()
        comment = make_comment(is_shadowed=True, guest_key=key)

        with mock.patch('urllib.request.urlopen') as urlopen:
            CentrifugoNotifier().comment_created(comment)

        [request] = [call.args[0] for call in urlopen.call_args_list]
        body = orjson.loads(request.data)
        self.assertEqual(request.full_url, 'http://centrifugo.test/api/broadcast')
        self.assertEqual(request.get_header('X-api-key'), 'test-api-key')
        self.assertEqual(body['channels'], [MODERATORS, f'comments.guest.{key}'])
        self.assertEqual(body['data']['type'], 'comment.created')
        self.assertEqual(body['data']['comment']['id'], str(comment.pk))

    def test_a_failed_broadcast_does_not_raise(self):
        with mock.patch('urllib.request.urlopen', side_effect=ConnectionError), self.assertLogs('comments.live'):
            CentrifugoNotifier().comment_created(make_comment())
