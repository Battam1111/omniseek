"""GitHub starred: the repos your GitHub account starred, newest star first (``starred_at``).

Named searches and sensors use it. The digest's own GitHub-stars puller is the one that pulls stars
into the digest (OmniSeek's shadow run beside it was withdrawn on 2026-10-20).

Endpoint: ``GET /user/starred?per_page=100&sort=created&direction=desc``, the stars of the account the
GitHub key belongs to, with ``Accept: application/vnd.github.star+json``, so each row is
``{starred_at, repo}``. ``$EYE_GITHUB_STARRED_USER`` names another account
(``GET /users/<user>/starred``). Egress goes through the shared ``_github`` client (OmniSeek's GitHub
token, pacing, 429 breaker), the way every GitHub-backed source does.

Increment by ``starred_at``: a run lists the stars of the last 30 days (at most 3 pages) and the
sensor's (source, source_id) baseline decides which are new. No watermark is kept here on purpose:
a named drill would advance it and the sensor would then miss what the drill saw. source_id is the
repo full name (the comparison's primary key).
"""

from __future__ import annotations

import datetime as _dt
import logging
import os
from typing import Optional
from urllib.parse import quote

from omniseek.core import _github, auth, diag
from omniseek.core.normalize import Document, jsonsafe, keyword_score_filter, mk_signal, to_utc
from omniseek.core.sources.api._base import BaseAPIAdapter

logger = logging.getLogger(__name__)

ENV_USER = "EYE_GITHUB_STARRED_USER"
PER_PAGE = 100
MAX_PAGES = 3
LOOKBACK_DAYS = 30
TIMEOUT = 20
STAR_ACCEPT = "application/vnd.github.star+json"
_WILDCARD = {"", "*", "all"}

auth.register_template("github", {
    "token": "", "_help": "Code search, your own stars, and higher limits. A personal access token that needs no "
                          "permission: https://github.com/settings/tokens"})


def starred_user() -> str:
    """The account named in the environment, or "" for the one the key belongs to."""
    return os.environ.get(ENV_USER, "").strip()


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


class GitHubStarredAdapter(BaseAPIAdapter):
    name = "github_starred"
    description = (
        "GitHub starred: the repos your own GitHub account starred in the last 30 days, newest star first "
        "(repo, description, language, stars, starred_at)."
    )
    needs_credentials = True
    key_file = "github"
    kind = "stream"
    domains = ["bookmarks", "code"]
    regions: list = []
    modes = ["MONITOR", "RECALL"]
    rank_locally = False
    cache_ttl = 1800
    search_label = "starred"
    sensor_window = PER_PAGE * MAX_PAGES

    async def asearch(self, query: str, limit: int = 10) -> list[Document]:
        # One cache entry and one upstream run serve every query and limit (keyed on the user so an
        # override never reads another user's cache); a non-wildcard query filters lexically.
        docs = await super().asearch(f"user:{starred_user()}", self.sensor_window)
        q = (query or "").strip().lower()
        if q not in _WILDCARD:
            docs = keyword_score_filter(docs, query)
        return docs[:limit]

    def _raw_fetch(self, query: str, limit: int) -> list:
        user = starred_user()
        cutoff = _now() - _dt.timedelta(days=LOOKBACK_DAYS)
        rows: list = []
        for page in range(1, MAX_PAGES + 1):
            data = _github.get_json(
                f"/users/{quote(user, safe='')}/starred" if user else "/user/starred",
                params={"per_page": PER_PAGE, "sort": "created", "direction": "desc", "page": page},
                headers={"Accept": STAR_ACCEPT},
                timeout=TIMEOUT,
            )
            if not isinstance(data, list):
                if page == 1:
                    raise RuntimeError(f"github_starred: listing the stars of {user or 'the account'} failed")
                diag.note("github_starred.list", body=f"page {page} failed; kept the {len(rows)} stars before it")
                break
            older = False
            for row in data:
                if not isinstance(row, dict) or not isinstance(row.get("repo"), dict):
                    continue
                t = to_utc(row.get("starred_at"))
                if t is None:
                    # Without starred_at the Accept header did not take: refuse the page rather than
                    # pass off plain repos as new stars.
                    raise RuntimeError("github_starred: a row lacks starred_at (star+json Accept not honoured)")
                if t < cutoff:
                    older = True
                    break
                rows.append(row)
            if older or len(data) < PER_PAGE:
                break
        return rows

    async def ahealth_check(self) -> tuple[Optional[bool], str]:
        return await _github.ahealth()

    def _to_document(self, row: dict) -> Optional[Document]:
        repo = row.get("repo") or {}
        full_name = repo.get("full_name")
        if not full_name:
            return None
        topics = repo.get("topics") or []
        language = repo.get("language") or ""
        tags = list(topics)[:10]
        if language and language not in tags:
            tags.append(language)
        stars = repo.get("stargazers_count") or 0
        return Document(
            source="github_starred",
            source_id=full_name,
            url=repo.get("html_url") or f"https://github.com/{full_name}",
            title=full_name,
            content=repo.get("description") or "",
            author=(repo.get("owner") or {}).get("login"),
            date=to_utc(row.get("starred_at")),
            signals=mk_signal("stars", stars, kind="engagement", by="github_starred/stars"),
            tags=tags,
            metadata={
                "starred_at": row.get("starred_at"),
                "full_name": full_name,
                "language": language,
                "topics": topics,
                "stars": stars,
                "pushed_at": repo.get("pushed_at"),
                "raw": jsonsafe({k: repo.get(k) for k in (
                    "id", "full_name", "html_url", "description", "language", "topics",
                    "stargazers_count", "forks_count", "pushed_at", "created_at")}),
            },
        )
