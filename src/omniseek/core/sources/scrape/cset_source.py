"""CSET (Georgetown CSET): AI-policy think-tank reports via the WordPress REST API.

The Center for Security and Emerging Technology (cset.georgetown.edu) is the leading
US think-tank on AI policy, compute / semiconductor export controls, AI safety and
national-security implications of emerging tech. Its analysis (reports, data briefs,
blog, expert commentary) is the empty think-tank cell in OmniSeek: high-signal,
policy-grade primary analysis the open web buries under news re-prints.

The site runs on WordPress, whose REST API exposes every published post keyless:

    GET https://cset.georgetown.edu/wp-json/wp/v2/posts?search=<q>&per_page=N&_embed

Response: a JSON list of posts, each with ``title.rendered`` (HTML, entity-encoded),
``excerpt.rendered`` / ``content.rendered`` (HTML prose), ``link`` (the canonical
article URL), ``date`` (ISO ``YYYY-MM-DDTHH:MM:SS``), and (with ``_embed``) an
``_embedded`` block carrying the author and the post's taxonomy terms (topics / tags).

Thin subclass over BaseScrapeAdapter: the cache check / atomic set_docs /
self-registration ritual lives in the base; this adapter declares its facets and
fills the two hooks (_raw_fetch = the /posts search GET; _to_documents = the
post -> report-Document map). ``rank`` stays default-False: the WP search
endpoint already returns server relevance order, so we keep it byte-faithful and let
OmniSeek's ranked search re-score across sources when it needs cross-source relevance.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from omniseek.core import http, paging, relevance
from omniseek.core.normalize import Document, html_fragment_text, jsonsafe, to_utc
from omniseek.core.sources.scrape._base import BaseScrapeAdapter

logger = logging.getLogger(__name__)

API_URL = "https://cset.georgetown.edu/wp-json/wp/v2/posts"
TIMEOUT = 15
# WordPress 'search' relevance is weak (LIKE-based + date-skewed), so a narrow per_page can
# miss CSET's own on-topic reports while returning off-topic recent posts (proven in a live
# WebSearch head-to-head). Pull a WIDE candidate pool, then re-rank locally with OmniSeek's
# shared BM25 scorer and cap to the caller's limit (see _to_documents).
# Also the page: 30 with _embed is 2.6 MB in 9.8 s, 100 is 8.2 MB in 26.9 s, past TIMEOUT (2026-12-01).
_CANDIDATE_POOL = 30


class CSETAdapter(BaseScrapeAdapter):
    name = "cset"
    needs_credentials = False
    description = "CSET (Georgetown): US AI-policy think-tank reports on compute/export controls, AI safety, and national security (keyless WordPress REST API)"
    cache_ttl = 900

    # routing facets (the router reads these class attrs; do NOT touch facets.json)
    kind = "lookup"
    domains = ["policy", "safety"]
    modes = ["STRUCTURE", "RECALL"]

    async def _araw_fetch(self, query: str, limit: int) -> Optional[Any]:
        async def _page(index: int, n: int) -> Optional[list]:
            data = await http.aget_json(
                API_URL, params={"search": query, "per_page": n, "page": index + 1, "_embed": "1"}, timeout=TIMEOUT)
            return data if isinstance(data, list) else None

        # One page (the candidate pool) unless more is asked for; then page on (paging.py).
        return await paging.anumbered(_page, max(limit, _CANDIDATE_POOL), _CANDIDATE_POOL, label="cset",
                                      key=lambda p: p.get("id") if isinstance(p, dict) else None)

    def _to_documents(self, raw: Any, query: str, limit: int) -> list[Document]:
        if not isinstance(raw, list):
            return []  # WP returns a bare list of posts; an error payload is a dict -> skip
        docs: list[Document] = []
        for post in raw:  # the WIDE candidate pool (see _raw_fetch); re-ranked + capped below
            if not isinstance(post, dict):
                continue
            try:
                doc = self._post_to_doc(post)
            except Exception as exc:  # noqa: BLE001 (a malformed post is skipped, not fatal)
                logger.debug("Skipping malformed CSET post: %s", exc)
                continue
            if doc is not None:
                docs.append(doc)
        # WP 'search' is LIKE-based + date-skewed (proven to dump off-topic recent posts while
        # missing CSET's own on-topic reports). Re-rank the wide pool with OmniSeek's shared BM25
        # scorer (title 3x + content 1x), keep only query matches, cap to limit -> a real
        # relevance search. A term-less query keeps WP's own order (relevance.query_terms empty).
        if docs and relevance.query_terms(query):
            scores = relevance.doc_scores(docs, query)
            docs = [d for _s, d in sorted(zip(scores, docs), key=lambda x: x[0], reverse=True)
                    if _s > 0.0]
        return docs[:limit]

    def _post_to_doc(self, post: dict) -> Optional[Document]:
        title = _clean_text((post.get("title") or {}).get("rendered"))
        if not title:
            return None

        post_id = str(post.get("id") or "")
        url = post.get("link") or ""

        # Prefer the full content body; fall back to the excerpt when content is empty.
        content = _strip_html((post.get("content") or {}).get("rendered"))
        if not content:
            content = _strip_html((post.get("excerpt") or {}).get("rendered"))

        date = to_utc(post.get("date"))
        author = _embedded_author(post)
        tags = _embedded_terms(post)

        return Document(
            source=self.name,
            source_id=post_id or url or title,
            url=url,
            title=title,
            content=content,
            author=author,
            date=date,
            tags=tags,
            metadata={
                "excerpt": _strip_html((post.get("excerpt") or {}).get("rendered")),
                "raw": jsonsafe(post),
            },
        )


def _strip_html(value: Any) -> str:
    """Lossy HTML -> text for a WordPress ``rendered`` field. Prefer markdownify (already a
    dep, keeps link/heading structure); fall back to plain text (html_fragment_text) so the
    adapter never hard-fails on odd HTML."""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        from markdownify import markdownify as html_to_md
        return html_to_md(value, heading_style="ATX").strip()
    except Exception:  # noqa: BLE001 (markdownify can be picky on weird HTML)
        return html_fragment_text(value)


def _clean_text(value: Any) -> str:
    """A WP title is short HTML (entity-encoded, occasional inline tags). Strip tags and
    unescape entities (``&#8217;`` -> the apostrophe) for a clean one-line title."""
    if not isinstance(value, str):
        return ""
    return html_fragment_text(value)


def _embedded_author(post: dict) -> Optional[str]:
    """With ``_embed`` the author object is under ``_embedded.author[0].name`` (can be absent
    or unnamed for syndicated / external-byline posts)."""
    authors = (post.get("_embedded") or {}).get("author") or []
    for a in authors:
        if isinstance(a, dict):
            nm = (a.get("name") or "").strip()
            if nm:
                return nm
    return None


def _embedded_terms(post: dict) -> list[str]:
    """With ``_embed`` the taxonomy terms (topics / categories / tags) are grouped under
    ``_embedded['wp:term']`` as a list of term-lists. Flatten the names, drop the
    placeholder ``Uncategorized``, and de-duplicate while preserving order."""
    groups = (post.get("_embedded") or {}).get("wp:term") or []
    seen: set[str] = set()
    tags: list[str] = []
    for group in groups:
        if not isinstance(group, list):
            continue
        for term in group:
            if not isinstance(term, dict):
                continue
            nm = (term.get("name") or "").strip()
            if nm and nm.lower() != "uncategorized" and nm not in seen:
                seen.add(nm)
                tags.append(nm)
    return tags


# Registration is automatic via BaseScrapeAdapter.__init_subclass__ (no module-tail ceremony).
