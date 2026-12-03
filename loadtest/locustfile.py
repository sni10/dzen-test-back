"""Load test: what the SPA does, with the same GraphQL queries.

    uv run --group loadtest locust -f loadtest/locustfile.py --host http://localhost:8080

Posting needs the CAPTCHA answer: like a real client cannot, the test reads it from the local Redis
(REDIS_URL, default the compose one on 127.0.0.1:6380). No bypass in the application.
"""
import json
import os
import random
import time

import gevent
import redis
from locust import HttpUser, between, constant_throughput, events, task
from websockets.sync.client import connect as ws_connect

REPLIES_PAGE = 10
SORTS = ['CREATED_AT_DESC', 'CREATED_AT_ASC', 'USER_NAME_ASC', 'USER_NAME_DESC', 'EMAIL_ASC', 'EMAIL_DESC']
WORDS = ['comment', 'reply', 'release', 'search', 'комментарий', 'ответ', 'релиз', 'поиск']
USER_AGENT = 'seed (locust)'  # `manage.py seed --clear` removes the posts of the load test too

FIELDS = """
  id userName email homePage text isUfo byModerator score repliesCount depth createdAt parentId rootId
  myVote bookmarked isMine originalText isShadowed
  attachments { id kind url originalName size width height status }
"""
REPLY_FIELDS = f'{FIELDS} parent {{ id userName text }}'
FEED = f"""
query Feed($page: Int!, $sort: CommentSort!, $first: Int!) {{
  comments(page: $page, sort: $sort) {{
    totalCount page pageSize pageCount
    items {{
      {FIELDS}
      replies(first: $first) {{
        hasMore endCursor
        items {{ {REPLY_FIELDS} replies(first: $first) {{ hasMore endCursor items {{ {REPLY_FIELDS} }} }} }}
      }}
    }}
  }}
}}"""
THREAD = f"""
query Thread($id: ID!, $first: Int!) {{
  comment(id: $id) {{
    {REPLY_FIELDS}
    replies(first: $first) {{
      hasMore endCursor
      items {{ {REPLY_FIELDS} replies(first: $first) {{ hasMore endCursor items {{ {REPLY_FIELDS} }} }} }}
    }}
  }}
}}"""
SEARCH = 'query($q: String!) { search(query: $q) { totalCount items { highlight comment { id } } } }'
STATS = 'query { stats { comments ufo shadowed myComments myBookmarks } }'

captchas = redis.Redis.from_url(os.environ.get('REDIS_URL', 'redis://127.0.0.1:6380/0'))
page_count = 1  # learnt from the first feed answer


@events.test_start.add_listener
def check_redis(**kwargs):
    captchas.ping()


class Tab(HttpUser):
    """An open SPA tab: its own IP and the live socket."""

    abstract = True

    def on_start(self):
        self.client.headers['User-Agent'] = USER_AGENT
        # Every visitor has its own IP, so rate limits apply per visitor, as in production. Only a proxy that trusts
        # the test machine passes it on (the local Caddy); the production Caddy replaces it with the real address.
        self.ip = f'10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}'
        self.client.headers['X-Forwarded-For'] = self.ip
        # Comments this visitor has seen: per visitor, as visibility is (a shadow-banned author sees own posts)
        self.seen_ids: list[str] = []
        self.socket = self.pump = None
        # An open tab holds the live socket (Centrifugo) for as long as it is open, as the SPA does: a token from
        # the app, then Centrifugo's connect command
        started = time.perf_counter()
        try:
            token = self.client.get('/api/live/token/', name='live token').json()['token']
            url = self.host.replace('http', 'ws', 1) + '/connection/websocket'
            self.socket = ws_connect(url, origin=self.host, user_agent_header=USER_AGENT, open_timeout=15,
                                     additional_headers={'X-Forwarded-For': self.ip})
            self.socket.send(json.dumps({'id': 1, 'connect': {'token': token, 'name': 'locust'}}))
            reply = json.loads(self.socket.recv(timeout=15).splitlines()[0])
            if 'error' in reply:
                raise ConnectionError(reply['error'])
            self.pump = gevent.spawn(self.answer_pings)
            error = None
        except Exception as exc:  # noqa: BLE001 — reported to Locust as a failure
            error = exc
        events.request.fire(request_type='WS', name='live socket', response_time=(time.perf_counter() - started) * 1000,
                            response_length=0, exception=error, context={})

    def answer_pings(self):
        """Reads the events (and drops them) and answers Centrifugo's pings: an empty object, every 25 s."""
        try:
            while True:
                for line in self.socket.recv().splitlines():
                    if line == '{}':
                        self.socket.send('{}')
        except Exception:  # noqa: BLE001 — closed: the visitor left or the server dropped it
            pass

    def on_stop(self):
        if self.pump:
            self.pump.kill()
        if self.socket:
            self.socket.close()

    def gql(self, name, query, variables=None):
        with self.client.post('/graphql', json={'query': query, 'variables': variables or {}}, name=name,
                              catch_response=True) as response:
            body = response.json() if response.ok else {}
            if body.get('errors'):
                response.failure(body['errors'][0]['message'])
            return body.get('data')

    def read_feed(self, page, sort, name):
        global page_count
        data = self.gql(name, FEED, {'page': page, 'sort': sort, 'first': REPLIES_PAGE})
        if data:
            page_count = data['comments']['pageCount']
            self.seen_ids.extend(item['id'] for item in data['comments']['items'][:5])
            del self.seen_ids[:-100]


class Visitor(Tab):
    """Reads: the feed (first pages most), threads, search, stats."""

    wait_time = between(1, 4)

    @task(10)
    def feed_first_page(self):
        self.read_feed(1, 'CREATED_AT_DESC', 'feed: first page')

    @task(4)
    def feed_sorted(self):
        page = min(page_count, int(random.paretovariate(1.2)))  # near pages much more often than deep ones
        self.read_feed(page, random.choice(SORTS), 'feed: other sort / page')

    @task(1)
    def feed_deep_page(self):
        self.read_feed(random.randint(1, page_count), random.choice(SORTS), 'feed: random deep page')

    @task(5)
    def thread(self):
        if self.seen_ids:
            self.gql('thread', THREAD, {'id': random.choice(self.seen_ids), 'first': REPLIES_PAGE})

    @task(3)
    def stats(self):
        self.gql('stats', STATS)

    @task(2)
    def search(self):
        self.gql('search', SEARCH, {'q': random.choice(WORDS)})



class Writer(Tab):
    """Posts at a fixed pace, whatever the response times: WRITERS of them, each 9 comments a minute (the production
    limit is 10 per IP). 1 000 000 comments a day = ~12 a second = 80 writers; a peak of ~30 a second = 200."""

    fixed_count = int(os.environ.get('WRITERS', 80))
    wait_time = constant_throughput(0.15)

    def on_start(self):
        super().on_start()
        self.read_feed(1, 'CREATED_AT_DESC', 'feed: first page')  # comments to reply to

    @task
    def post(self):
        captcha = self.client.get('/api/captcha/', name='captcha')
        if not captcha.ok:
            return
        key = captcha.json()['key']
        answer = captchas.get(f'captcha:{key}')
        reply_to = random.choice(self.seen_ids) if self.seen_ids and random.random() < 0.6 else None
        with self.client.post('/api/comments/', name='post comment' + (' (reply)' if reply_to else ''), json={
            'user_name': 'Locust', 'email': 'locust@example.com', 'parent': reply_to,
            'text': f'Load test <strong>{random.choice(WORDS)}</strong> {random.random():.6f}',
            'captcha_key': key, 'captcha_answer': answer.decode() if answer else '',
        }, catch_response=True) as response:
            if response.status_code == 400:
                response.failure(f'400 {response.text[:200]}')  # the reason, not just the code
