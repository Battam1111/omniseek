"""ukri_gtr - UK Gateway to Research (GtR): awarded UKRI research grants (STRUCTURE).

Gateway to Research (https://gtr.ukri.org) is UKRI's public window onto every grant the UK
research councils fund (EPSRC / BBSRC / ESRC / MRC / AHRC / NERC / STFC / Innovate UK / Research
England). Its keyless JSON API returns, per award: title, abstract, funder, grant category, research
topics, lead organisation and lead person, participating organisations + award amounts. OmniSeek's
FIRST UK funding source (it had US NSF/NIH/grants_gov and Canadian NSERC/SSHRC/CIHR, but no UK):
for a PhD eyeing a UK postdoc/faculty track, knowing which UK labs hold EPSRC/BBSRC grants in
NLP/ML - amounts, institutions, people, abstracts - is direct career-targeting intel web search
cannot return as structured records. The UK sibling of sshrc_awards / nih_reporter.

Razor (STRUCTURE): the per-award record (title, abstract, funder, topics, org, PI, award amount)
beats web search's prose. Telos: a researcher mapping the fundable UK ML landscape = where the
funded work + hireable labs are.

Access via the public GtR API v3 (no auth, no key; the reference is https://gtr.ukri.org/openapi.yaml):
  GET https://gtr.ukri.org/api/v3/awards?query=<query>&size=<20..100>
  -> {"awardList": [{"awardListItem": {id, href, uiPath, projectTitle, projectStatus, grantRefNumber,
        grantCategory, totalGrantValue, startDate, endDate (ISO 8601), fundingOrgName,
        fundingOrgLongName, leadOrgName, leadOrgRegion, leadPersonName{preferredName, ...},
        leadPersonRole}}, ...], "paging", "totals", "facets", "common"}
  GET https://gtr.ukri.org/api/v3/awards/<id>
  -> the same awardListItem plus {projectAdditionalData.abstractText,
        classifications[]{classificationText, type, percentageFunding},
        participantValues[]{organisationName, role, projectCost, grantOffer}, links, ...}
The list carries no abstract, so each of the first _DETAIL_MAX results is read once more by id,
_DETAIL_CONCURRENCY at a time (ten took 2.0 s on 2026-12-22); a detail that cannot be read leaves that
result with its list fields. The API REJECTS a page size below 20 with a 400, so _araw_fetch always
requests >=20 and trims to the caller's limit. It answers 429 past an unpublished rate limit.

The v2 API this source used before (/gtr/api/projects) was switched off: 410 with a pointer to the new
one, first seen 2026-12-22 (the guide page was last updated 2026-12-07). v3 is announced as beta.

rank stays default-False: the endpoint returns its own relevance order. In the broad sweep like the
other funding sources.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from omniseek.core import http
from omniseek.core.normalize import Document, jsonsafe, to_utc
from omniseek.core.sources.scrape._base import BaseScrapeAdapter

logger = logging.getLogger(__name__)

SITE = "https://gtr.ukri.org"
API_URL = SITE + "/api/v3/awards"
_MIN_SIZE = 20   # openapi.yaml, parameter size: minimum 20, maximum 100
_MAX_SIZE = 100
_DETAIL_MAX = 20           # one list page of details at most: the service asks for restraint and answers 429
_DETAIL_CONCURRENCY = 5    # measured 2026-12-22: ten details, five at a time, 2.0 s, no 429


class UKRIGtRAdapter(BaseScrapeAdapter):
    name = "ukri_gtr"
    needs_credentials = False
    description = (
        "英国 UKRI Gateway to Research (GtR) - 英国研究理事会已批科研经费 (眼首个英国经费源, 此前有美国 "
        "NSF/NIH/grants_gov 与加拿大 NSERC/SSHRC/CIHR). 覆盖 EPSRC/BBSRC/ESRC/MRC/AHRC/NERC/STFC/Innovate "
        "UK. 逐笔项目: 标题 + 摘要 + 资助方 + grant category + 研究主题 + 牵头机构与负责人 + 参与机构与金额 (GBP). "
        "博士赴英找实验室/资助方向/机构的一手结构 (网搜给不出). Keyless JSON API. STRUCTURE, 命名钻取 (omniseek_search 单源 raw)."
    )
    cache_ttl = 21600  # 6h: an awarded-grant index changes slowly
    kind = "lookup"
    domains = ["funding"]
    regions = ["uk"]
    modes = ["STRUCTURE"]
    url_host = "gtr.ukri.org"

    async def _araw_fetch(self, query: str, limit: int) -> Optional[Any]:
        """The list page, then the details of its first results: {"awards": [award, ...], "paging"}.
        An award is the detail body, or the bare list entry when its detail could not be read."""
        want = max(1, min(int(limit), _MAX_SIZE))
        page = await http.aget_json(
            API_URL,
            headers={"Accept": "application/json"},
            params={"query": query or "", "size": max(_MIN_SIZE, want)},
            timeout=20,
        )
        if not isinstance(page, dict):
            return page
        entries = [e for e in (page.get("awardList") or [])
                   if isinstance(e, dict) and isinstance(e.get("awardListItem"), dict)][:want]
        slots = asyncio.Semaphore(_DETAIL_CONCURRENCY)

        async def _one(entry: dict) -> Any:
            guid = entry["awardListItem"].get("id")
            if not isinstance(guid, str) or not guid:
                return None
            async with slots:
                return await http.aget_json(f"{API_URL}/{guid}", headers={"Accept": "application/json"}, timeout=15)

        settled = await asyncio.gather(*(_one(e) for e in entries[:_DETAIL_MAX]), return_exceptions=True)
        awards = list(entries)
        for i, got in enumerate(settled):
            if isinstance(got, BaseException):
                logger.debug("ukri_gtr: detail of %s raised: %s", entries[i]["awardListItem"].get("id"), got)
            elif isinstance(got, dict) and isinstance(got.get("awardListItem"), dict):
                awards[i] = got
        return {"awards": awards, "paging": page.get("paging")}

    def _to_documents(self, raw: Any, query: str, limit: int) -> list[Document]:
        if not isinstance(raw, dict):
            return []
        docs = (self._award_to_doc(a) for a in (raw.get("awards") or [])[:limit])
        return [d for d in docs if d is not None]

    # -- doc builder (pure: no network, golden-fixture friendly) --
    def _award_to_doc(self, award: Any) -> Optional[Document]:
        item = award.get("awardListItem") if isinstance(award, dict) else None
        if not isinstance(item, dict):
            return None
        title = self._str(item.get("projectTitle"))
        if not title:
            return None  # an untitled project is unusable in a result list
        ref, guid = self._str(item.get("grantRefNumber")), self._str(item.get("id"))
        path = self._str(item.get("uiPath"))
        url = SITE + path if path.startswith("/") else self._str(item.get("href"))
        if not (ref or guid) or not url:
            return None  # no stable identity, or nothing to open -> drop

        funder = self._str(item.get("fundingOrgLongName")) or self._str(item.get("fundingOrgName"))
        category = self._str(item.get("grantCategory"))
        status = self._str(item.get("projectStatus"))
        lead_org = self._str(item.get("leadOrgName"))
        person = self._person(item.get("leadPersonName"))
        topics = self._topics(award.get("classifications"))
        cost, offer = self._amounts(award.get("participantValues"))
        value = item.get("totalGrantValue")
        value = float(value) if self._num(value) else None
        abstract = self._str((award.get("projectAdditionalData") or {}).get("abstractText"))

        return Document(
            source=self.name,
            source_id=ref or guid,
            url=url,
            title=title,
            content=self._content(title, abstract, funder, category, lead_org, person, value, topics),
            author=person or lead_org or funder or None,
            date=to_utc(item.get("startDate")) or to_utc(item.get("endDate")),
            signals={},
            tags=self._tags(funder, category, status, topics),
            metadata={
                "grant_ref": ref,
                "project_id": guid or None,
                "lead_funder": funder or None,
                "grant_category": category or None,
                "status": status or None,
                "lead_organisation": lead_org or None,
                "lead_org_region": self._str(item.get("leadOrgRegion")) or None,
                "lead_person": person or None,
                "lead_person_role": self._str(item.get("leadPersonRole")) or None,
                "research_topics": topics,
                "total_grant_value_gbp": value,
                "project_cost_gbp": cost,
                "grant_offer_gbp": offer,
                "start": item.get("startDate"),
                "end": item.get("endDate"),
                "raw": jsonsafe(award),
            },
        )

    # -- helpers --
    @staticmethod
    def _str(v: Any) -> str:
        return v.strip() if isinstance(v, str) else ""

    @staticmethod
    def _num(v: Any) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool)

    @classmethod
    def _person(cls, name: Any) -> str:
        """The lead person's name: preferredName, else first name + surname. Empty when absent."""
        if not isinstance(name, dict):
            return ""
        return cls._str(name.get("preferredName")) or " ".join(
            x for x in (cls._str(name.get("firstName")), cls._str(name.get("surname"))) if x)

    @classmethod
    def _topics(cls, items: Any) -> list[str]:
        """classificationText of each classification, dropping empties, repeats and the GtR
        placeholder 'Unclassified'. Empty list when the award carries none (studentships often)."""
        out: list[str] = []
        for it in items if isinstance(items, list) else []:
            t = cls._str(it.get("classificationText")) if isinstance(it, dict) else ""
            if t and t.lower() != "unclassified" and t not in out:
                out.append(t)
        return out

    @classmethod
    def _amounts(cls, parts: Any) -> tuple[Optional[float], Optional[float]]:
        """(total projectCost, total grantOffer) in GBP summed across participants; None for a total
        no participant carries (research-council grants list no participants at all)."""
        rows = [p for p in parts if isinstance(p, dict)] if isinstance(parts, list) else []
        cost = sum(float(p["projectCost"]) for p in rows if cls._num(p.get("projectCost")))
        offer = sum(float(p["grantOffer"]) for p in rows if cls._num(p.get("grantOffer")))
        return (cost or None), (offer or None)

    @staticmethod
    def _content(title: str, abstract: str, funder: str, category: str, lead_org: str,
                 person: str, value: Optional[float], topics: list[str]) -> str:
        """Human-readable body: a funding header line + the abstract, whole; the title stands in
        when the award has no abstract."""
        # A line without labels: a label's words ("project", "status") would match every query that has them.
        head = " · ".join(x for x in ("UKRI", funder, category, lead_org, person,
                                      f"£{value:,.0f}" if value else "", ", ".join(topics)) if x)
        return f"{head}. {abstract or title}"

    @staticmethod
    def _tags(funder: str, category: str, status: str, topics: list[str]) -> list[str]:
        tags = ["funding", "uk"]
        for t in [funder, category, status, *topics]:
            if t and t not in tags:
                tags.append(t)
        return tags

# Registration is automatic via BaseScrapeAdapter.__init_subclass__ (no module-tail ceremony).
