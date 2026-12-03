import uuid
from unittest import mock

from django.test import TestCase
from django.urls import reverse
from rest_framework_simplejwt.tokens import AccessToken

from accounts.models import User
from comments.search import search
from comments.viewer import Viewer
from moderation.services import ModerationService

from .factories import make_comment
from .test_create import RecordingNotifier


def ids(query, viewer=None):
    return [comment.pk for comment in search(query, viewer or Viewer.anonymous(), 1).comments]


class SearchTests(TestCase):
    def test_russian_and_english_word_forms(self):
        ru = make_comment(text='Интересные комментарии к статье')
        en = make_comment(text='Two replies were posted')

        self.assertEqual(ids('комментарий'), [ru.pk])
        self.assertEqual(ids('reply'), [en.pk])
        self.assertEqual(ids('nothing like this'), [])

    def test_every_word_must_match(self):
        both = make_comment(text='release notes')
        make_comment(text='release date')

        self.assertEqual(ids('notes release'), [both.pk])

    def test_by_author_name(self):
        comment = make_comment(user_name='Rum8', text='Hello')

        self.assertEqual(ids('rum8'), [comment.pk])

    def test_markup_is_not_searchable(self):
        make_comment(text='<strong>bold</strong> <a href="https://example.com" rel="nofollow">link</a>')

        self.assertEqual(ids('strong'), [])
        self.assertEqual(ids('nofollow'), [])

    def test_highlight_is_escaped_html_with_marks(self):
        comment = make_comment(text='Proof: 1 &lt; 2 &amp; <i>search</i> works')

        found = search('search', Viewer.anonymous(), 1)

        self.assertEqual(found.highlights[comment.pk], 'Proof: 1 &lt; 2 &amp; <mark>search</mark> works')

    def test_no_highlight_when_only_the_name_matches(self):
        comment = make_comment(user_name='Rum8', text='Hello')

        self.assertNotIn(comment.pk, search('rum8', Viewer.anonymous(), 1).highlights)

    def test_newest_first_with_few_and_with_many_matches(self):
        old, new = make_comment(text='queue'), make_comment(text='queue')

        self.assertEqual(ids('queue'), [new.pk, old.pk])
        with mock.patch('comments.search.FEW', 0):  # the walk along the primary key
            self.assertEqual(ids('queue'), [new.pk, old.pk])

    def test_shadowed_comments_are_found_only_by_the_author_and_moderators(self):
        key = uuid.uuid4()
        hidden = make_comment(text='hidden spam', is_shadowed=True, guest_key=key)

        self.assertEqual(ids('spam'), [])
        self.assertEqual(ids('spam', Viewer(guest_key=uuid.uuid4())), [])
        self.assertEqual(ids('spam', Viewer(guest_key=key)), [hidden.pk])
        self.assertEqual(ids('spam', Viewer(is_moderator=True)), [hidden.pk])

    def test_moderation_takes_effect_at_once(self):
        moderator = User.objects.create_user('Mod', 'mod@example.com', 'pw', role=User.Role.ADMIN)
        author = User.objects.create_user('Spam', 'spam@example.com', 'pw')
        first, second = make_comment(user=author, text='buy now'), make_comment(user=author, text='buy more')
        service = ModerationService(RecordingNotifier())

        service.ufo(moderator, first.pk)
        self.assertEqual(ids('buy'), [second.pk])  # the hidden text is not searchable even by its author

        service.shadowban(moderator, second.pk)
        self.assertEqual(ids('buy'), [])


class SearchGraphQLTests(TestCase):
    query = 'query($q: String!) { search(query: $q) { totalCount items { highlight comment { id text } } } }'

    def search(self, q, user=None):
        headers = {'Authorization': f'Bearer {AccessToken.for_user(user)}'} if user else {}
        return self.client.post(reverse('graphql'), {'query': self.query, 'variables': {'q': q}},
                                content_type='application/json', headers=headers).json()

    def test_results_with_highlights(self):
        comment = make_comment(text='GraphQL search works')

        result = self.search('search')['data']['search']

        self.assertEqual(result['totalCount'], 1)
        self.assertEqual(result['items'][0]['comment']['id'], str(comment.pk))
        self.assertEqual(result['items'][0]['highlight'], 'GraphQL <mark>search</mark> works')

    def test_bad_queries(self):
        self.assertEqual(self.search('   ')['errors'][0]['message'], 'Type something to search for')
        self.assertIn('At most', self.search('x' * 201)['errors'][0]['message'])
        self.assertEqual(self.search('!!!')['data']['search']['totalCount'], 0)  # no words at all
