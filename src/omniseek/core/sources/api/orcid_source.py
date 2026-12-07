"""ORCID — authenticated researcher CV records via the keyless public API.

ORCID is the global researcher-identifier registry: a stable iD per person plus a
self-asserted, often institution-verified CV (employments, educations, works,
fundings). OmniSeek's people-STRUCTURE lookup — given a researcher name it
resolves the iD and hands back the structured career record the open web only
scatters across faculty pages and CVs.

Access via the ORCID Public API v3.0 (no auth, no token needed in practice — the
docs describe OAuth but the public read endpoints answer with a bare
``Accept: application/json`` header; this is live-confirmed, decode-by-probe):
  (a) name resolution
      GET https://pub.orcid.org/v3.0/expanded-search/?q=<query>
      → {"expanded-result": [{"orcid-id": "0000-0002-...", ...}, ...]}
  (b) one researcher's record
      GET https://pub.orcid.org/v3.0/<orcid-id>/record
      → a deeply nested CV (see _record_to_doc for the exact field map)

This is a FAN-OUT lookup: one expanded-search, then a polite per-iD GET /record
for the top ``limit`` hits (one Document per researcher). The fan-out lives
in ``_raw_fetch`` (it returns the already-fetched (iD, record) pairs); the per-record
decode is the pure, golden-fixturable ``_record_to_doc``.

Robustness contract: a failed expanded-search ⇒ _raw_fetch returns None ⇒ search ⇒
[] (the adapter contract). A single record that fails to fetch or to decode is
skipped, never fatal to the batch. The ORCID record JSON wraps almost every scalar
in {"value": ...}, so the decode unwraps defensively layer by layer (every .get
guards None).

Two routes pick the iDs the fan-out reads (metadata.route says which):
  NAME: the query is an ORCID iD, or exactly the given + family name of one of the first
      20 records q=given-and-family-names:("<query>") returns (also trying the family-first
      reading of a 2 to 4 character CJK name: 吴德华 -> "德华 吴"; the phrase alone also
      matches a record named "... (Machine Learning)"): the query goes to expanded-search
      as typed, as before.
  KEYWORD: anything else: q=keyword:(<w1> AND <w2> ...), the researchers whose own ORCID
      keywords hold every word (a bare query matches every field, so a topic used to
      bring back people unrelated to it). Largest page: rows 1000 (1001 answers 400,
      probed 2026-12-01); the fan-out reads the first iDs as on the name route.
The name check and the keyword search go out together; the name route then asks
expanded-search once more with the bare query. Part of the broad fan-out: a topic query
gets the people who list it among their keywords, or nobody. rank stays default-False:
expanded-search returns server relevance order and the fan-out preserves it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any, Optional

from omniseek.core import http, paging
from omniseek.core.normalize import Document, jsonsafe, mk_signal, to_utc
from omniseek.core.sources.scrape._base import BaseScrapeAdapter

logger = logging.getLogger(__name__)

API_BASE = "https://pub.orcid.org/v3.0"
SEARCH_URL = f"{API_BASE}/expanded-search/"
PROFILE_URL = "https://orcid.org/{orcid}"
# ORCID public read endpoints answer to a bare Accept header (no OAuth token in practice).
_ACCEPT = {"Accept": "application/json"}
# Cap the per-iD detail fan-out so a large limit can never hammer the unregistered
# public endpoint; expanded-search itself returns far more than we ever drill.
_MAX_FANOUT = 8
_NAME_ROWS = 20  # a name check reads this many phrase hits for an exact given + family name
_ROWS_MAX = 1000  # expanded-search rows ceiling (1001 answers 400, probed 2026-12-01)
_ORCID_ID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dXx]$")
_CJK_NAME_RE = re.compile(r"^[\u4e00-\u9fff]{2,4}$")
_SOLR_SPECIAL_RE = re.compile(r'([+\-&|!(){}\[\]^"~*?:\\/])')


def _name_variants(query: str) -> list[str]:
    """The query as a name, plus the given-then-family reading of a family-first CJK name."""
    name = " ".join(query.replace('"', " ").replace("\\", " ").split())
    variants = [name]
    if _CJK_NAME_RE.match(name):
        variants.append(f"{name[1:]} {name[0]}")  # family-first CJK name, stored given-then-family
    return variants


def _name_query(query: str) -> str:
    """Solr query for records whose name field holds ``query`` (a phrase match, so it also finds
    longer names around it; ``_is_name`` keeps only exact ones)."""
    return " OR ".join(f'given-and-family-names:("{v}")' for v in _name_variants(query))


def _is_name(found: Any, query: str) -> bool:
    """Some returned record's given + family name IS the query (case- and space-insensitive)."""
    if not isinstance(found, dict):
        return False
    want = {v.casefold() for v in _name_variants(query)}
    for item in found.get("expanded-result") or []:
        if isinstance(item, dict):
            full = " ".join(f"{item.get('given-names') or ''} {item.get('family-names') or ''}".split())
            if full.casefold() in want:
                return True
    return False


def _keyword_query(query: str) -> str:
    """Solr query: researchers whose ORCID keywords hold every word of ``query``."""
    words = [_SOLR_SPECIAL_RE.sub(r"\\\1", w) for w in query.split()]
    words = [w for w in words if w and w.upper() not in ("AND", "OR", "NOT")]
    return "keyword:(" + " AND ".join(words) + ")" if words else ""


class OrcidAdapter(BaseScrapeAdapter):
    name = "orcid"
    needs_credentials = False
    description = ("ORCID: researcher iD + authenticated CV record (employments / educations / "
                   "works / fundings / keywords) via the keyless public v3.0 API. A researcher's name "
                   "or ORCID iD pulls their structured career record; any other query finds the "
                   "researchers whose own ORCID keywords hold every word. metadata.route says which "
                   "('name' / 'keyword'). STRUCTURE, people-lookup, pub.orcid.org.")
    cache_ttl = 86400  # 24h: a researcher's CV changes slowly
    kind = "lookup"
    domains = ["people"]
    modes = ["STRUCTURE"]

    async def _araw_fetch(self, query: str, limit: int) -> Optional[list[tuple[str, dict]]]:
        """Async ``_raw_fetch``: same URLs, params, headers, timeouts, fan-out cap and
        None-return contract, with the per-iD /record GETs run CONCURRENTLY rather than one at a time.

        The expanded-search stays FIRST and alone: its iD list is a REAL dependency, nothing can be
        fetched before it lands. Only the fan-out over those mutually independent iDs is parallel,
        which is where the whole cost was (up to _MAX_FANOUT records, latencies summed).

        Why BATCHES and not one gather over every candidate: the fan-out cap counts SUCCESSES, not
        attempts (a record that fails to fetch is skipped and the walk moves on to the next
        candidate). One gather over all candidates would fire requests the serial version never
        would. Asking for exactly the shortfall each round preserves BOTH numbers: the same count of
        records returned, and the same total number of requests, since serial and batched alike stop
        at the attempt that fills the cap. Only the concurrency inside a round is new.

        Order and de-duplication are untouched: candidates are pre-filtered in expanded-search order
        with the SAME first-wins dedup the serial loop did, and pairs are appended in that order."""
        q = (query or "").strip()
        route = "name"
        if not _ORCID_ID_RE.match(q):
            kw = _keyword_query(q)

            async def _keyword_page(index: int, n: int) -> Optional[list]:
                if not kw:
                    return []
                got = await http.aget_json(SEARCH_URL, params={"q": kw, "rows": n, "start": index * n},
                                           headers=_ACCEPT, timeout=15)
                if not isinstance(got, dict):
                    return None
                res = got.get("expanded-result") or []
                return res if isinstance(res, list) else None

            name_hit, keyword_results = await asyncio.gather(
                http.aget_json(SEARCH_URL, params={"q": _name_query(q), "rows": _NAME_ROWS},
                               headers=_ACCEPT, timeout=15),
                paging.anumbered(_keyword_page, limit, _ROWS_MAX, label=self.name,
                                 key=lambda it: it.get("orcid-id") if isinstance(it, dict) else None),
            )
            if not _is_name(name_hit, q):
                route = "keyword"
        if route == "keyword":
            if keyword_results is None:
                return None
            results = keyword_results
        else:
            search = await http.aget_json(SEARCH_URL, params={"q": query},
                                          headers=_ACCEPT, timeout=15)
            if not isinstance(search, dict):
                return None  # search endpoint unreachable / unparseable ⇒ [] upstream
            results = search.get("expanded-result") or []
            if not isinstance(results, list):
                return None

        n = max(1, min(int(limit), _MAX_FANOUT))
        # Pure-CPU pre-pass: the eligible iDs in server order, first-wins deduped — exactly the
        # sequence the serial loop walked, just computed before any egress instead of during it.
        candidates: list[str] = []
        seen: set[str] = set()
        for item in results:
            if not isinstance(item, dict):
                continue
            oid = item.get("orcid-id")
            if not isinstance(oid, str) or not oid or oid in seen:
                continue
            seen.add(oid)
            candidates.append(oid)

        async def _one(oid: str) -> Any:
            return await http.aget_json(f"{API_BASE}/{oid}/record",
                                        headers=_ACCEPT, timeout=15)

        pairs: list[tuple[str, dict]] = []
        need = n
        i = 0
        while need > 0 and i < len(candidates):
            batch = candidates[i:i + need]
            i += len(batch)
            settled = await asyncio.gather(*(_one(o) for o in batch), return_exceptions=True)
            for oid, record in zip(batch, settled):
                if isinstance(record, BaseException):
                    # A record that cannot be fetched is a MISS, exactly like a non-dict body:
                    # skipped, never fatal to the batch (the module header's stated contract).
                    logger.debug("orcid: record %s raised: %s", oid, record)
                    continue
                if isinstance(record, dict):
                    pairs.append((oid, record, route))
                    need -= 1
        return pairs

    def _to_documents(self, raw: Any, query: str, limit: int) -> list[Document]:
        if not isinstance(raw, list):
            return []
        docs: list[Document] = []
        for pair in raw[:limit]:
            if not (isinstance(pair, (list, tuple)) and len(pair) in (2, 3)):
                continue
            oid, record = pair[0], pair[1]
            doc = self._record_to_doc(oid, record, pair[2] if len(pair) == 3 else "name")
            if doc is not None:
                docs.append(doc)
        return docs

    # ------------------------------------------------------------------ decode
    def _record_to_doc(self, orcid_id: Any, record: Any, route: str = "name") -> Optional[Document]:
        """One ORCID /record payload → one Document. Pure + total: returns None
        on a missing iD, never raises on the deep nesting (every layer guards None)."""
        if not isinstance(orcid_id, str) or not orcid_id:
            return None  # no stable iD ⇒ no doc
        if not isinstance(record, dict):
            record = {}

        person = record.get("person") or {}
        activities = record.get("activities-summary") or {}

        name = self._full_name(person)
        employments = self._summaries(activities.get("employments"), "employment-summary")
        educations = self._summaries(activities.get("educations"), "education-summary")
        works = self._work_titles(activities.get("works"))
        keywords = self._keywords(person.get("keywords"))

        current_org = self._latest_org(employments)
        title = name or orcid_id
        if current_org:
            title = f"{title} ({current_org})"

        content = self._compose_content(name, employments, educations, works)
        if keywords:
            content = (content + "\n\n## Keywords\n" + ", ".join(keywords)).strip()
        date = self._latest_date(employments, works)

        return Document(
            source=self.name,
            source_id=orcid_id,
            url=PROFILE_URL.format(orcid=orcid_id),
            title=title,
            content=content,
            author=name or None,
            date=date,
            signals=self._works_signal(works),
            tags=[o for o in (current_org,) if o],
            metadata={
                "route": route,
                "orcid_id": orcid_id,
                "name": name,
                "keywords": keywords,
                "employments": employments,
                "educations": educations,
                "works": works,
                "raw": jsonsafe(record),
            },
        )

    # ------------------------------------------------------------- field helpers
    @staticmethod
    def _unwrap(node: Any) -> Optional[str]:
        """ORCID wraps scalars as {"value": "..."}; pull the string out, else None."""
        if isinstance(node, dict):
            val = node.get("value")
            return val if isinstance(val, str) and val.strip() else None
        if isinstance(node, str) and node.strip():
            return node
        return None

    @classmethod
    def _full_name(cls, person: dict) -> str:
        """person.name.{given-names,family-name} → "Given Family" (either part may be absent)."""
        name = person.get("name") or {}
        if not isinstance(name, dict):
            return ""
        given = cls._unwrap(name.get("given-names")) or ""
        family = cls._unwrap(name.get("family-name")) or ""
        full = " ".join(p for p in (given, family) if p).strip()
        if full:
            return full
        # Fall back to the public credit-name if structured parts are absent.
        return cls._unwrap(name.get("credit-name")) or ""

    @classmethod
    def _keywords(cls, block: Any) -> list[str]:
        """person.keywords.keyword[].content -> the researcher's own keyword list."""
        if not isinstance(block, dict):
            return []
        out: list[str] = []
        for kw in block.get("keyword") or []:
            if isinstance(kw, dict):
                v = kw.get("content")
                if isinstance(v, str) and v.strip() and v.strip() not in out:
                    out.append(v.strip())
        return out

    @classmethod
    def _summaries(cls, group_block: Any, summary_key: str) -> list[dict]:
        """employments / educations share one shape:
            {affiliation-group: [{summaries: [{<summary_key>: {...}}, ...]}, ...]}
        Flatten each affiliation summary to a compact {role, org, start, end} dict."""
        out: list[dict] = []
        if not isinstance(group_block, dict):
            return out
        groups = group_block.get("affiliation-group") or []
        if not isinstance(groups, list):
            return out
        for group in groups:
            if not isinstance(group, dict):
                continue
            for summary in (group.get("summaries") or []):
                if not isinstance(summary, dict):
                    continue
                node = summary.get(summary_key) or {}
                if not isinstance(node, dict):
                    continue
                org = node.get("organization") or {}
                out.append({
                    "role": node.get("role-title"),
                    "org": org.get("name") if isinstance(org, dict) else None,
                    "start": cls._date_str(node.get("start-date")),
                    "end": cls._date_str(node.get("end-date")),
                })
        return out

    @classmethod
    def _work_titles(cls, works_block: Any, cap: int = 10) -> list[dict]:
        """activities.works.{group: [{work-summary: [{title:{title:{value}}, type,
        publication-date, ...}]}]} → a flat list of compact work dicts (first ``cap``)."""
        out: list[dict] = []
        if not isinstance(works_block, dict):
            return out
        groups = works_block.get("group") or []
        if not isinstance(groups, list):
            return out
        for group in groups:
            if not isinstance(group, dict):
                continue
            for ws in (group.get("work-summary") or []):
                if not isinstance(ws, dict):
                    continue
                title_block = ws.get("title") or {}
                title = None
                if isinstance(title_block, dict):
                    title = cls._unwrap(title_block.get("title"))
                if not title:
                    continue
                out.append({
                    "title": title,
                    "type": ws.get("type"),
                    "date": cls._date_str(ws.get("publication-date")),
                })
                if len(out) >= cap:
                    return out
        return out

    @staticmethod
    def _date_str(date_block: Any) -> Optional[str]:
        """ORCID dates are {year:{value}, month:{value}, day:{value}} (month/day optional).
        → "YYYY", "YYYY-MM", or "YYYY-MM-DD". None if there is no year."""
        if not isinstance(date_block, dict):
            return None

        def part(key: str) -> Optional[str]:
            node = date_block.get(key)
            if isinstance(node, dict):
                v = node.get("value")
                return v if isinstance(v, str) and v.strip() else None
            return None

        year = part("year")
        if not year:
            return None
        month = part("month")
        day = part("day")
        out = year
        if month:
            out += f"-{month.zfill(2)}"
            if day:
                out += f"-{day.zfill(2)}"
        return out

    @staticmethod
    def _latest_org(employments: list[dict]) -> Optional[str]:
        """Best-effort "current affiliation": the first employment with an open end-date
        (still active), else the first listed org. ORCID lists most-recent first."""
        for emp in employments:
            if emp.get("org") and not emp.get("end"):
                return emp["org"]
        for emp in employments:
            if emp.get("org"):
                return emp["org"]
        return None

    @classmethod
    def _latest_date(cls, employments: list[dict], works: list[dict]) -> Optional[datetime]:
        """Newest YYYY[-MM[-DD]] across employment starts + work dates → a datetime, else None."""
        candidates: list[datetime] = []
        for src in (employments, works):
            for item in src:
                raw = item.get("start") or item.get("date")
                d = to_utc(raw) if isinstance(raw, str) else None
                if d is not None:
                    candidates.append(d)
        return max(candidates) if candidates else None

    @staticmethod
    def _compose_content(name: str, employments: list[dict],
                         educations: list[dict], works: list[dict]) -> str:
        """Human-readable CV summary: recent affiliations + a few representative work titles."""
        lines: list[str] = []
        if name:
            lines.append(f"# {name}")

        def fmt_aff(a: dict) -> str:
            role = a.get("role")
            org = a.get("org")
            span = a.get("start") or ""
            if a.get("end"):
                span = f"{span} to {a['end']}".strip()
            head = " at ".join(p for p in (role, org) if p) or (org or "")
            return f"{head} ({span})".strip() if span else head

        emp_lines = [fmt_aff(e) for e in employments[:4] if (e.get("role") or e.get("org"))]
        if emp_lines:
            lines.append("")
            lines.append("## Employment")
            lines.extend(f"- {l}" for l in emp_lines)

        edu_lines = [fmt_aff(e) for e in educations[:3] if (e.get("role") or e.get("org"))]
        if edu_lines:
            lines.append("")
            lines.append("## Education")
            lines.extend(f"- {l}" for l in edu_lines)

        work_lines = []
        for w in works[:5]:
            t = w.get("title")
            if not t:
                continue
            d = w.get("date")
            work_lines.append(f"- {t}" + (f" ({d})" if d else ""))
        if work_lines:
            lines.append("")
            lines.append("## Selected works")
            lines.extend(work_lines)

        return "\n".join(lines).strip()

    @staticmethod
    def _works_signal(works: list[dict]) -> dict:
        """Number of listed works → an engagement-class signal (the researcher's output scale).
        Empty ⇒ {} (no fabricated zero)."""
        if not works:
            return {}
        return mk_signal("works", len(works), kind="engagement",
                         by="orcid/works.count", unit="works")

    # ---------------------------------------------------------------- liveness
    async def ahealth_check(self) -> tuple[bool, str]:
        """Cheap liveness: a bare expanded-search answers without any per-iD fan-out."""
        try:
            raw = await http.aget_json(SEARCH_URL, params={"q": "Einstein"},
                                headers=_ACCEPT, timeout=15)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {str(exc)[:80]}"
        if not isinstance(raw, dict):
            return False, "expanded-search returned nothing"
        return True, "OK"

# Registration is automatic via BaseScrapeAdapter.__init_subclass__ (no module-tail ceremony).
