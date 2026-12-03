"""The GraphQL endpoint: schema, limits against expensive queries, per-request context, shared answer cache."""
import asyncio
import hashlib
import json
from dataclasses import dataclass

import orjson
import strawberry
from asgiref.sync import sync_to_async
from cross_web import HTTPException  # what Strawberry turns into an HTTP error response
from django.conf import settings
from django.core.cache import cache
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.http import HttpRequest, HttpResponse
from graphql import FieldNode, GraphQLError, OperationDefinitionNode, OperationType, parse
from strawberry.django.views import AsyncGraphQLView
from strawberry.extensions import MaxAliasesLimiter, MaxTokensLimiter, QueryDepthLimiter

from accounts.graphql import AccountMutation, AccountQuery
from accounts.models import User
from accounts.tokens import user_from_request
from comments.graphql.loaders import CommentLoaders
from comments.graphql.queries import CommentQuery
from comments.graphql.reactions import ReactionMutation, ReactionQuery
from comments.models import Attachment, Comment
from comments.viewer import Viewer
from moderation.graphql import ModerationMutation, ModerationQuery

MAX_DEPTH = 10  # comments > items > replies > items > replies ... ~4 levels of replies in one query
MAX_ALIASES = 15
MAX_TOKENS = 2000


@dataclass
class Context:
    request: HttpRequest
    response: HttpResponse
    viewer: Viewer
    loaders: CommentLoaders
    user: User | None = None


@strawberry.type
class Query(CommentQuery, AccountQuery, ReactionQuery, ModerationQuery):
    pass


@strawberry.type
class Mutation(AccountMutation, ReactionMutation, ModerationMutation):
    pass


class Schema(strawberry.Schema):
    def process_errors(self, errors, execution_context=None):
        """Log only real failures. Client mistakes are already returned in the response, a traceback for them
        is noise: errors before execution (parse, validation, limits, variable coercion — no `path`) and
        GraphQLError raised on purpose by resolvers."""
        unexpected = [
            error for error in errors
            if error.path is not None and not isinstance(error.original_error, GraphQLError)
        ]
        if unexpected:
            super().process_errors(unexpected, execution_context)


schema = Schema(
    query=Query,
    mutation=Mutation,
    extensions=[
        QueryDepthLimiter(max_depth=MAX_DEPTH),
        MaxAliasesLimiter(max_alias_count=MAX_ALIASES),
        MaxTokensLimiter(max_token_count=MAX_TOKENS),
    ],
)


# Shared answers. The feed and a thread look the same to every viewer who is not signed in and has no own
# shadow-banned comments: votes, bookmarks and isMine exist only for accounts. That is almost every visitor, and
# these two queries are most of the traffic, so their answers are shared from the cache for a few seconds
# (settings.GRAPHQL_SHARED_CACHE_SECONDS). A new, changed or deleted comment or attachment drops them at once.
# ponytail: votes and bulk moderation (queryset.update, no signals) show after the TTL only; bump the version there
# too if seconds of lag ever matter.
SHARED_ROOT_FIELDS = frozenset({'comments', 'comment'})
SHARED_VERSION_KEY = 'graphql:shared:version'


def shared_query_key(body: bytes) -> str | None:
    """Cache key of a request that only reads the feed or a thread; None for anything else (mutations included)."""
    try:
        data = json.loads(body)
        document = parse(data['query'])
    except (ValueError, KeyError, TypeError, GraphQLError):
        return None
    if len(document.definitions) != 1:  # several operations or fragments: not worth parsing further
        return None
    operation = document.definitions[0]
    if not isinstance(operation, OperationDefinitionNode) or operation.operation != OperationType.QUERY:
        return None
    if not all(isinstance(field, FieldNode) and field.name.value in SHARED_ROOT_FIELDS
               for field in operation.selection_set.selections):
        return None
    raw = json.dumps([data['query'], data.get('variables') or {}], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


async def sees_own_hidden(request: HttpRequest) -> bool:
    """A guest with own shadow-banned comments sees them in the feed: their answer is not the shared one."""
    guest_key = getattr(request, 'guest_key', None)
    return guest_key is not None and await Comment.objects.filter(guest_key=guest_key, is_shadowed=True).aexists()


@receiver([post_save, post_delete], sender=Comment, dispatch_uid='graphql-shared-comment')
@receiver([post_save, post_delete], sender=Attachment, dispatch_uid='graphql-shared-attachment')
def drop_shared_answers(sender, instance, created=False, **kwargs):
    # A new comment does not drop them: at 12 comments a second every answer was recomputed all the time. The
    # answers live GRAPHQL_SHARED_CACHE_SECONDS (1 s), so a new comment is in the feed within a second (open pages
    # get it at once over the live socket). Changes and deletions (moderation) still drop them at once.
    if created:
        return
    # A shadowed comment is in no shared answer (shadowing itself is a queryset.update, no signal here): a banned
    # spammer posting every second must not empty the cache for everyone
    if sender is Comment and instance.is_shadowed:
        return
    try:
        cache.incr(SHARED_VERSION_KEY)
    except ValueError:  # no version yet (or evicted)
        cache.set(SHARED_VERSION_KEY, 1, None)


class GraphQLView(AsyncGraphQLView):
    # Shared answers being computed in this process: the same question asked meanwhile waits for that answer instead
    # of computing it again. A new comment changes the key (the version), so nobody gets an answer older than it.
    computing: dict[str, asyncio.Future] = {}

    async def dispatch(self, request: HttpRequest, *args, **kwargs):
        ttl = settings.GRAPHQL_SHARED_CACHE_SECONDS
        key = (ttl and request.method == 'POST' and 'HTTP_AUTHORIZATION' not in request.META
               and shared_query_key(request.body))
        if not key or await sees_own_hidden(request):
            return await super().dispatch(request, *args, **kwargs)
        cache_key = f'graphql:shared:{await cache.aget(SHARED_VERSION_KEY, 0)}:{key}'
        if (hit := await cache.aget(cache_key)) is not None:
            return HttpResponse(hit, content_type='application/json')
        if (computing := self.computing.get(cache_key)) is not None:
            # shield: a waiter whose client left must not cancel the answer the others wait for
            if (answer := await asyncio.shield(computing)) is not None:
                return HttpResponse(answer, content_type='application/json')
            return await super().dispatch(request, *args, **kwargs)  # that one failed: answer on its own
        computing = self.computing[cache_key] = asyncio.get_running_loop().create_future()
        answer = None
        try:
            response = await super().dispatch(request, *args, **kwargs)
            if response.status_code == 200 and b'"errors"' not in response.content:
                answer = response.content
                await cache.aset(cache_key, answer, ttl)
            return response
        finally:
            del self.computing[cache_key]
            computing.set_result(answer)

    def encode_json(self, data):
        return orjson.dumps(data)  # several times faster than json.dumps on the large feed answers

    def decode_json(self, data):
        # A body that is not UTF-8 (a Windows console sending cp1251) is the client's error: 400, not 500
        try:
            return super().decode_json(data)
        except UnicodeDecodeError as error:
            raise HTTPException(400, 'The request body must be UTF-8 JSON') from error

    async def get_context(self, request: HttpRequest, response: HttpResponse) -> Context:
        user = await sync_to_async(user_from_request)(request)  # Authorization: Bearer <access token>
        viewer = Viewer.of(user, getattr(request, 'guest_key', None))
        return Context(request=request, response=response, viewer=viewer, loaders=CommentLoaders(viewer), user=user)
