"""Full-text search over comments: Postgres, no separate search server.

Comment.search is a stored generated column: the text (not of a comment hidden by a moderator) through the
'russian' configuration, which stems Cyrillic words with the Russian stemmer and Latin ones with the English
(so "комментарии" finds "комментарий", "replies" finds "reply"), plus the author's name as is. A GIN index
over it; the database keeps it current on every save, no indexing task.

Newest first, like the feed: for a word in half of the comments Postgres walks the primary key and stops at the
page, instead of weighing every match (500 ms per query on a million comments). The count stops at MAX_COUNTED.
"""
import html
import re
from dataclasses import dataclass

from django.contrib.postgres.search import SearchHeadline, SearchQuery
from django.db.models import Case, F, Func, TextField, Value, When

from .models import Comment
from .viewer import Viewer

PAGE_SIZE = 25
MAX_COUNTED = 10_000
FEW = 1000  # matches up to which the page is picked from the ids, not by walking the table
MAX_WORDS = 10
START, STOP = '\x02', '\x03'  # around the matches in the headline; become <mark> after escaping


def to_query(text: str) -> SearchQuery | None:
    """Every word must match (as in the text, stemmed, or in the name)."""
    query = None
    for word in re.findall(r'\w+', text)[:MAX_WORDS]:
        either = SearchQuery(word, config='russian') | SearchQuery(word, config='simple')
        query = either if query is None else query & either
    return query


@dataclass(frozen=True)
class SearchResult:
    comments: list[Comment]
    highlights: dict[int, str]  # comment id -> escaped text with <mark> around the matches
    total: int


def search(text: str, viewer: Viewer, page: int) -> SearchResult:
    query = to_query(text)
    if query is None:
        return SearchResult([], {}, 0)
    found = Comment.objects.visible_to(viewer).filter(search=query)
    total = found[:MAX_COUNTED].count()  # no order: stops at MAX_COUNTED matches
    offset = (page - 1) * PAGE_SIZE
    if total < FEW:
        # Few matches: all their ids from the search index, sorted here. Walking the primary key (below) would read
        # the whole table looking for them: Postgres expects the matches to come soon and keeps walking (800 ms)
        ids = sorted(found.values_list('id', flat=True), reverse=True)[offset:offset + PAGE_SIZE]
        page_rows = found.filter(pk__in=ids)
    else:
        # Many: newest first by id (it grows with time), walking the primary key until the page is full
        page_rows = found.order_by('-id')[offset:offset + PAGE_SIZE]
    tagless = Func(F('text'), Value('<[^>]*>'), Value(''), Value('g'), function='regexp_replace',
                   output_field=TextField())
    plain = Case(When(is_ufo=True, then=Value('')), default=tagless, output_field=TextField())
    rows = sorted(page_rows.annotate(headline=SearchHeadline(
        plain, query, config='russian', start_sel=START, stop_sel=STOP, max_fragments=1, max_words=30, min_words=10,
    )), key=lambda row: -row.pk)
    highlights = {row.pk: _marked(row.headline) for row in rows if START in row.headline}
    return SearchResult(rows, highlights, total)


def _marked(headline: str) -> str:
    """The text was HTML: unescape the entities, escape everything, then the markers become <mark>."""
    return html.escape(html.unescape(headline)).replace(START, '<mark>').replace(STOP, '</mark>')
