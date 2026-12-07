"""NSF Award Search — US National Science Foundation research grants via the keyless v1 API.

The NSF Award Search Web API exposes every NSF-funded award: the PI, the awardee
institution, the obligated/total dollar amounts, and the full project abstract.
OmniSeek's US-research-funding STRUCTURE source — filterable grant records (by
keyword / institution / PI) the open web cannot hand back as data. Fills the
grants/funding gap (zero coverage before this).

Access via the public v1 API (no auth, no key):
  GET https://api.nsf.gov/services/v1/awards.json?keyword=<q>&rpp=<limit>&printFields=...
Response: {"response": {"award": [{id, title, abstractText, pdPIName, awardeeName,
  startDate, fundsObligatedAmt, estimatedTotalAmt, ...}, ...], "serviceNotification": ...}}
The award page URL is CONSTRUCTED from the id (no url field in the payload), which is
why this is a thin coded adapter rather than a declarative ``sources.json`` row.

A thin BaseScrapeAdapter subclass: the cache check / atomic set_docs / self-registration
ritual lives in the base; this declares its facets and fills the two hooks. rank stays
default-False (the API returns its own order for the keyword). US-only federal
science grants, searched by institution / PI / topic; in the broad sweep.

Recon trail: brain note eye-free-api-probe-2026-06-21 (live-probed; response field names
confirmed by omniseek_read from OmniSeek host — the sandboxed build environment DNS-blackholes api.nsf.gov).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from omniseek.core import http, paging
from omniseek.core.normalize import Document, jsonsafe, mk_signal, to_utc
from omniseek.core.sources.scrape._base import BaseScrapeAdapter

API_URL = "https://api.nsf.gov/services/v1/awards.json"
AWARD_URL = "https://www.nsf.gov/awardsearch/showAward?AWD_ID={id}"
# Only fields confirmed present in the live probe response are requested, so the
# decode never depends on a guessed printField name.
_FIELDS = ("id,title,abstractText,pdPIName,awardeeName,awardeeStateCode,"
           "fundsObligatedAmt,estimatedTotalAmt,startDate,expDate")
# NSF's page: rpp "in the range of 1 to 25 ... it's the upper limit as well"
# (https://resources.research.gov/common/webapi/awardapisearch-v1.htm); offset is 1-based (offset=1 is
# the first record; probed 2026-12-01, offset 1 and 26 at rpp 25 gave disjoint pages). The API does
# answer a larger rpp, but then drops printFields and sends every field (12 MB at rpp 3000).
_PAGE_MAX = 25


class NSFAwardsAdapter(BaseScrapeAdapter):
    name = "nsf_awards"
    needs_credentials = False
    description = ("NSF Award Search: US National Science Foundation research grants "
                   "(PI / award amount / awardee institution / full abstract); name it to "
                   "drill US federal funding by topic / institution / PI. STRUCTURE, keyless "
                   "api.nsf.gov; fills the grants/funding gap.")
    cache_ttl = 21600  # 6h: grant records change slowly
    kind = "lookup"
    domains = ["funding"]
    regions = ["us"]
    modes = ["STRUCTURE"]

    async def _araw_fetch(self, query: str, limit: int) -> Optional[Any]:
        # The award search in pages of 25 (offset paging); {"response": {"award": [...]}} or None.
        async def _page(index: int, n: int) -> Optional[list]:
            raw = await http.aget_json(
                API_URL,
                params={"keyword": query, "rpp": n, "offset": index * n + 1,
                        "printFields": _FIELDS},
                timeout=15,
            )
            if not isinstance(raw, dict):
                return None
            return ((raw.get("response") or {}).get("award")) or []
        awards = await paging.anumbered(_page, limit, _PAGE_MAX, label=self.name,
                                         key=lambda a: a.get("id"))
        return None if awards is None else {"response": {"award": awards}}

    def _to_documents(self, raw: Any, query: str, limit: int) -> list[Document]:
        if not isinstance(raw, dict):
            return []
        awards = ((raw.get("response") or {}).get("award")) or []
        docs: list[Document] = []
        for award in awards[:limit]:
            doc = self._award_to_doc(award)
            if doc is not None:
                docs.append(doc)
        return docs

    def _award_to_doc(self, award: Any) -> Optional[Document]:
        if not isinstance(award, dict):
            return None
        aid = award.get("id")
        title = award.get("title")
        if not aid or not title:
            return None  # no stable id / title ⇒ no usable doc
        amt = award.get("fundsObligatedAmt") or award.get("estimatedTotalAmt")
        return Document(
            source=self.name,
            source_id=str(aid),
            url=AWARD_URL.format(id=aid),
            title=title,
            content=award.get("abstractText") or title,
            author=award.get("pdPIName"),
            date=self._parse_date(award.get("startDate")),
            signals=self._amount_signal(amt),
            tags=[t for t in (award.get("awardeeStateCode"),) if t],
            metadata={
                "awardee": award.get("awardeeName"),
                "amount_obligated": award.get("fundsObligatedAmt"),
                "amount_total": award.get("estimatedTotalAmt"),
                "expires": award.get("expDate"),
                "raw": jsonsafe(award),
            },
        )

    @staticmethod
    def _amount_signal(amount: Any) -> dict:
        """Award dollar amount → an engagement-class signal (the grant's scale).
        Absent/non-numeric ⇒ {} (never raises)."""
        try:
            val = float(amount)
        except (TypeError, ValueError):
            return {}
        return mk_signal("award_amount", val, kind="engagement",
                         by="nsf_awards/fundsObligatedAmt", unit="USD")

    @staticmethod
    def _parse_date(raw: Any) -> Optional[datetime]:
        """NSF award dates are MM/DD/YYYY (e.g. '01/15/2025'). None on anything else."""
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            return to_utc(datetime.strptime(raw.strip(), "%m/%d/%Y"))
        except ValueError:
            return to_utc(raw)

# Registration is automatic via BaseScrapeAdapter.__init_subclass__ (no module-tail ceremony).
