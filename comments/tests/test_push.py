import json
import uuid
from base64 import urlsafe_b64encode
from unittest import mock

import http_ece
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from pywebpush import WebPushException
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import User
from comments import push
from comments.markup import CommentMarkup
from comments.models import PushSubscription
from comments.services import Author, CommentService, NewComment
from comments.tasks import push_reply
from common.guest import COOKIE_NAME

from .factories import make_comment
from .test_create import FakeCaptcha, RecordingNotifier

ENDPOINT = 'https://fcm.googleapis.com/fcm/send/abc'
DEVICE_KEY = ec.generate_private_key(ec.SECP256R1())
DEVICE_SECRET = b'0123456789abcdef'


def b64(data: bytes) -> str:
    return urlsafe_b64encode(data).rstrip(b'=').decode()


KEYS = {
    'p256dh': b64(DEVICE_KEY.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)),
    'auth': b64(DEVICE_SECRET),
}


def device(endpoint=ENDPOINT, **owner) -> PushSubscription:
    return PushSubscription.objects.create(endpoint=endpoint, **KEYS, **owner)


class AddressTests(SimpleTestCase):
    def test_only_push_services(self):
        for url in (ENDPOINT, 'https://updates.push.services.mozilla.com/wpush/v2/x',
                    'https://wns2-par02p.notify.windows.com/w/?token=x', 'https://web.push.apple.com/x'):
            self.assertTrue(push.is_push_service(url), url)
        for url in ('http://fcm.googleapis.com/x', 'https://redis:6379/', 'https://127.0.0.1/', 'https://evil.com/',
                    'https://evilfcm.googleapis.com/', 'https://fcm.googleapis.com.evil.com/', 'https://[bad',
                    'https://fcm.googleapis.com@evil.com/', 'https://fcm.googleapis.com:22/', 'fcm.googleapis.com'):
            self.assertFalse(push.is_push_service(url), url)

    def test_the_key_is_the_same_in_every_process(self):
        first = push.public_key()
        push.vapid.cache_clear()
        self.assertEqual(push.public_key(), first)
        self.assertEqual(len(first), 87)


class SubscribeTests(TestCase):
    def setUp(self):
        cache.clear()  # throttling counters
        self.url = reverse('push')
        self.guest = uuid.uuid4()
        self.client.cookies[COOKIE_NAME] = str(self.guest)

    def subscribe(self, endpoint=ENDPOINT, keys=KEYS, **headers):
        # expirationTime: browsers send it too
        return self.client.post(self.url, {'endpoint': endpoint, 'expirationTime': None, 'keys': keys},
                                content_type='application/json', headers=headers)

    def test_public_key(self):
        self.assertEqual(self.client.get(self.url).json(), {'public_key': push.public_key()})

    def test_the_device_follows_the_person(self):
        self.assertEqual(self.subscribe().status_code, 204)
        saved = PushSubscription.objects.get()
        self.assertEqual((saved.user_id, saved.guest_key, saved.p256dh), (None, self.guest, KEYS['p256dh']))

        user = User.objects.create_user('Rum8', 'r@example.com', 'a-long-password-1')
        self.subscribe(authorization=f'Bearer {AccessToken.for_user(user)}')
        saved = PushSubscription.objects.get()  # the same device
        self.assertEqual((saved.user_id, saved.guest_key), (user.pk, None))

    def test_rejects_other_addresses_and_bad_keys(self):
        self.assertEqual(self.subscribe(endpoint='https://redis:6379/').status_code, 400)
        self.assertEqual(self.subscribe(keys={'p256dh': 'x', 'auth': 'y'}).status_code, 400)
        self.assertFalse(PushSubscription.objects.exists())

    def test_unsubscribe(self):
        device(guest_key=self.guest)
        response = self.client.delete(self.url, {'endpoint': ENDPOINT}, content_type='application/json')
        self.assertEqual(response.status_code, 204)
        self.assertFalse(PushSubscription.objects.exists())


class WhoIsNotifiedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('Rum8', 'r@example.com', 'a-long-password-1')
        self.guest = uuid.uuid4()
        self.of_user = device(user=self.user)
        self.of_guest = device(ENDPOINT + '2', guest_key=self.guest)

    def test_the_author_of_the_parent(self):
        other = uuid.uuid4()
        by_user, by_guest = make_comment(user=self.user), make_comment(guest_key=self.guest)
        self.assertEqual(push.devices_to_notify(make_comment(parent=by_user, guest_key=other)), [self.of_user])
        self.assertEqual(push.devices_to_notify(make_comment(parent=by_guest, guest_key=other)), [self.of_guest])
        self.assertEqual(push.devices_to_notify(make_comment(parent=by_guest, user=self.user)), [self.of_guest])

    def test_nobody(self):
        by_user, by_guest = make_comment(user=self.user), make_comment(guest_key=self.guest)
        for reply in (
            make_comment(),  # not a reply
            make_comment(parent=make_comment()),  # the author is unknown
            make_comment(parent=by_user, user=self.user),  # to oneself
            make_comment(parent=by_guest, guest_key=self.guest),
            make_comment(parent=by_user, is_shadowed=True),  # the author of the parent does not see it
            make_comment(parent=by_user, is_ufo=True),
        ):
            self.assertEqual(push.devices_to_notify(reply), [])

    def test_the_latest_devices_only(self):
        newest = [device(f'{ENDPOINT}-{n}', user=self.user) for n in range(push.MAX_DEVICES)]
        found = push.devices_to_notify(make_comment(parent=make_comment(user=self.user)))
        self.assertEqual(found, newest[::-1])


class SendTests(TestCase):
    def setUp(self):
        guest = uuid.uuid4()
        self.device = device(guest_key=guest)
        self.second = device(ENDPOINT + '2', guest_key=guest)
        self.reply = make_comment(parent=make_comment(guest_key=guest), user_name='Anna',
                                  text='<strong>Hi</strong> &amp; bye')

    def test_the_device_can_read_it(self):
        self.second.delete()
        with mock.patch('requests.post', return_value=mock.Mock(status_code=201)) as post:
            push_reply(self.reply.pk)

        self.assertEqual(post.call_args.args[0], ENDPOINT)
        self.assertIn('vapid', post.call_args.kwargs['headers']['authorization'])
        body = http_ece.decrypt(post.call_args.kwargs['data'], private_key=DEVICE_KEY, auth_secret=DEVICE_SECRET)
        self.assertEqual(json.loads(body), {'title': 'Anna replied to you', 'body': 'Hi & bye',
                                            'tag': f'reply-{self.reply.pk}', 'url': f'/c/{self.reply.pk}'})

    def test_forgets_a_gone_device_and_still_sends_to_the_others(self):
        gone = WebPushException('gone', response=mock.Mock(status_code=410))
        with mock.patch('comments.push.webpush', side_effect=[gone, None]) as sent:
            push_reply(self.reply.pk)
        self.assertEqual(sent.call_count, 2)
        self.assertEqual(list(PushSubscription.objects.all()), [self.device])

    def test_a_failure_keeps_the_device(self):
        with mock.patch('comments.push.webpush', side_effect=ConnectionError), \
                self.assertLogs('comments.push', 'ERROR'):
            push_reply(self.reply.pk)
        self.assertEqual(PushSubscription.objects.count(), 2)

    def test_a_deleted_comment_is_skipped(self):
        push_reply(0)


class ServiceQueuesTests(TestCase):
    def test_only_replies_after_the_commit(self):
        captcha, queued = FakeCaptcha(), []
        service = CommentService(CommentMarkup(), captcha.service, lambda pk: None, RecordingNotifier(),
                                 push_reply=queued.append)

        def post(parent_id=None):
            return service.create(NewComment(user_name='A', email='a@example.com', text='Hi', parent_id=parent_id,
                                             captcha_key=captcha.new_key(), captcha_answer='Ab3Cd'), Author())

        with self.captureOnCommitCallbacks(execute=True):
            top = post()
            reply = post(top.pk)
            self.assertEqual(queued, [])
        self.assertEqual(queued, [reply.pk])
