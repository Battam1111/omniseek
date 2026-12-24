"""GitHub Trending — recently active ML/AI repos via GitHub Search API.

GitHub's /trending/<language> HTML page is the canonical "what's hot in
open-source" surface, but lacks an official API. We use GitHub's Search
Repositories API (which IS official) with the same intent: recently
pushed + sorted by stars.

Egress routes through the shared ``_github`` client, so this source finally
sends the token (off the unauth ~10/min Search ceiling onto the shared token),
gets paced under the 30/min Search limit, and shares the 429 / Retry-After
breaker + the single-flight /rate_limit health probe with the other GitHub
adapters.

This is DIFFERENT from `github_awesome_phd` adapter which surfaces curated
"awesome" lists. Here we surface dynamic / current-momentum repos.

Endpoint: GET /search/repositories?q=<query>+pushed:>YYYY-MM-DD&sort=stars
Response item: name, full_name, description, html_url, stargazers_count,
forks_count, language, topics[], owner.login, updated_at.

Migrated to ``BaseAPIAdapter`` (template method): the cache/registration/
ranking boilerplate now lives in the base; the two hooks below carry every
source-specific fact verbatim. ``rank_locally=False`` because the GitHub
Search API already ranks server-side (sort=stars, order=desc) — the base
preserves that server order, exactly as the hand-written version did (it
never called keyword_score_filter).
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

from omniseek.core import _github, paging
from omniseek.core.normalize import Document, jsonsafe, mk_signal, to_utc
from omniseek.core.sources.api._base import BaseAPIAdapter

logger = logging.getLogger(__name__)

TIMEOUT = 15
# GitHub search: per_page at most 100, `page` pages on, the first 1000 results reachable
# (https://docs.github.com/en/rest/search/search#search-repositories, "per_page" and "About search").
_PAGE_MAX = 100


class GitHubTrendingAdapter(BaseAPIAdapter):
    name = "github_trending"
    needs_credentials = False
    description = (
        "GitHub Trending: recently active ML/AI repos by stars "
        "(via GitHub Search API; complement to github_awesome_phd curated lists)"
    )
    # The GitHub Search API already orders by stars server-side; the base must
    # preserve that order verbatim (the hand-written version never lexically
    # re-ranked) → rank_locally=False.
    rank_locally = False
    cache_ttl = 1800
    search_label = "search"

    async def _araw_fetch(self, query: str, limit: int) -> list:
        """Async ``_raw_fetch``: BYTE-FAITHFUL mirror — same 30-day pushed filter, same q/params,
        same None->[] contract; ONLY the shared _github egress is swapped (_github.get_json -> await
        _github.aget_json, which shares the SAME breaker / rate pacer / token auth), one call per page
        (``paging.anumbered``: more than one only when ``limit`` exceeds 100)."""
        # Constrain to repos pushed in the last 30 days. This is the "trending"
        # signal — we want active not stale. The caller can refine via query.
        days_back = 30
        pushed_filter = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
        q = f"{query} pushed:>{pushed_filter}"

        async def _page(index: int, n: int) -> Optional[list]:
            data = await _github.aget_json(
                "/search/repositories",
                params={
                    "q": q,
                    "sort": "stars",
                    "order": "desc",
                    "per_page": n,
                    "page": index + 1,
                },
                timeout=TIMEOUT,
            )
            if data is None:
                return None
            return data.get("items") or []
        return (await paging.anumbered(_page, limit, _PAGE_MAX, label="github_trending",
                                           key=lambda r: r.get("id"))) or []

    async def afetch_url(self, url: str) -> Optional[Document]:
        host = (urlparse(url).hostname or "").lower()
        if host != "github.com":
            # Don't claim raw.githubusercontent.com URLs (handled by github_awesome_phd)
            return None
        # The repository's front page only. A page below it (/releases, /commit/<sha>, /tree/<ref>) is another
        # page: answered with the repository's card it came back as a successful read of the wrong thing.
        parts = urlparse(url).path.strip("/").split("/")
        if len(parts) != 2 or not all(parts):
            return None
        owner, repo_name = parts[0], parts[1].removesuffix(".git")
        repo = await _github.aget_json(
            f"/repos/{owner}/{repo_name}",
            timeout=TIMEOUT,
        )
        if repo is None:
            return None
        doc = self._to_document(repo)
        # What the page shows is the README; the one-line description alone left the reader with nothing.
        readme = await self._areadme(owner, repo_name)
        if doc is not None and readme:
            doc.content = f"{doc.content}\n\n{readme}".strip()
        return doc

    @staticmethod
    async def _areadme(owner: str, repo_name: str) -> str:
        """The repository's README as written, "" when it has none or it did not come. The contents API
        carries a file of up to 1 MB inline as base64 (docs.github.com, "Get a repository README")."""
        got = await _github.aget_json(f"/repos/{owner}/{repo_name}/readme", timeout=TIMEOUT)
        if not isinstance(got, dict) or got.get("encoding") != "base64":
            return ""
        try:
            return base64.b64decode(got.get("content") or "").decode("utf-8", "replace").strip()
        except ValueError:
            return ""

    async def ahealth_check(self) -> tuple[Optional[bool], str]:
        # Delegate to the shared single-flight /rate_limit probe (one upstream call for all three
        # GitHub-backed sources, token-authenticated, 60s-cached) instead of an own unauth probe.
        return await _github.ahealth()

    def _to_document(self, repo: dict) -> Optional[Document]:
        full_name = repo.get("full_name") or repo.get("name") or "(unnamed)"
        url = repo.get("html_url") or f"https://github.com/{full_name}"
        description = repo.get("description") or ""
        stars = repo.get("stargazers_count") or 0
        forks = repo.get("forks_count") or 0
        language = repo.get("language") or ""
        topics = repo.get("topics") or []
        owner = (repo.get("owner") or {}).get("login")

        updated_at = repo.get("pushed_at") or repo.get("updated_at")
        date = to_utc(updated_at)

        tags = list(topics)[:10]
        if language and language not in tags:
            tags.append(language)

        return Document(
            source="github_trending",
            source_id=str(repo.get("id") or full_name),
            url=url,
            title=full_name,
            content=description,
            author=owner,
            date=date,
            signals=mk_signal("stars", stars,
                              kind="engagement", by="github_trending/stars"),
            tags=tags,
            metadata={
                "full_name": full_name,
                "stars": stars,
                "forks": forks,
                "language": language,
                "topics": topics,
                "open_issues": repo.get("open_issues_count"),
                "raw": jsonsafe(repo),
            },
        )
