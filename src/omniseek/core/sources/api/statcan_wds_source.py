"""Statistics Canada WDS (Web Data Service) — Canadian official statistics, STRUCTURED.

StatCan's Web Data Service exposes every CANSIM/table time series as clean JSON, no
auth and no key. OmniSeek's Canada-specific macro-statistics STRUCTURE source: the
labour-force, price, population, and output series the open web can only narrate, handed
back as queryable numbers. Complements worldbank_stats (cross-country) with the higher
geographic / characteristic resolution of the Canadian national statistics office, which
matters for the immigration + labour-market telos (unemployment, employment, wages, CPI).

Two routes behind one query:

(1) LOOKUP, the original structured point lookup keyed on a small curated map of telos-relevant
CANSIM vectors, or a raw vector id used verbatim:

    "unemployment"    -> Canada unemployment rate (vector 2062815)
    "employment"      -> employment + participation + labour force (shared keywords)
    "cpi" / "inflation" -> CPI all-items (vector 41690973)
    "v41690973" / "41690973" -> that vector verbatim (bare-id passthrough)

One document = one vector: the latest-N-period series, latest period as the doc date and
every {refPer: value} pair in metadata (the trend, not one number). The latest value is the
engagement-class headline signal.

The lookup is taken only when every word of the query is understood: a word of a curated keyword,
Canada, a year or a function word (2026-12-01; "machine learning engineer jobs Toronto" held "jobs"
and came back as Canada's employment count).

(2) KEYWORD, any other query (or one whose lookup brought nothing back): the
tables whose English or French title holds every query word (each word matched at the start of
a title word), current tables first, newest release first. WDS has no search call and the
site's own search answers this host's requests with its 「Vérification de sécurité / Security
Check」 page (403, probed 2026-12-01), so the catalog is WDS getAllCubesListLite (every table,
8262 on 2026-12-01, 5 MB, about 7 s), read once a day and matched here. One document = one
TABLE: title, table code, frequency, period, last release, and how to name it for the numbers
(its series' vector ids are on the table page); no series is fetched.

Access (keyless REST, POST-only):
  POST https://www150.statcan.gc.ca/t1/wds/rest/getDataFromVectorsAndLatestNPeriods
       body = [{"vectorId": <int>, "latestN": <n>}, ...]
Response: a LIST of {"status": "SUCCESS", "object": {responseStatusCode, productId, coordinate,
  vectorId, vectorDataPoint: [{refPer, value, ...}]}}. A bad vector answers status SUCCESS with
  object.responseStatusCode == 4 and an empty vectorDataPoint (gated out to no doc).
The health probe uses the GET twin of the same data call (same host, same list shape); the exit-node
sweep refetches with the method the failure record names, so a POST probe would do as well:
  GET {REST}/getDataFromVectorByReferencePeriodRange?vectorIds=1&startRefPeriod=<date>&endReferencePeriod=<date>
Failure seen 2026-11-18: HTTP 403 with the WDS 「Vérification de sécurité / Security Check」 page on the
eye's exit address only (check-host nodes and the worker exit 200): an exit wall, not an adapter break.

Titles/units are NOT in the data response (getSeriesInfoFromVector returns thin labels like just
"Canada"), so they come from the curated map: a hand-written geo+characteristic label per vector,
which saves a second call and reads better. rank_locally=False: resolution IS the selection, so the
BM25 funnel must not drop the bare-vector-id case, and route 2 keeps its own order. Part of the
broad fan-out: route 2 answers a topic query with the tables about it, or nothing.
"""

from __future__ import annotations

import functools
import re
from datetime import date
from typing import Any, Optional

import anyio

from omniseek.core import cache, http, portal
from omniseek.core.normalize import Document, jsonsafe, mk_signal, to_utc
from omniseek.core.sources.api._base import BaseAPIAdapter

REST = "https://www150.statcan.gc.ca/t1/wds/rest"
DATA_URL = f"{REST}/getDataFromVectorsAndLatestNPeriods"
# The human-facing table page (canonical, clickable): productId zero-padded to 8 + "01".
TABLE_URL = "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid={pid}"
CUBES_URL = f"{REST}/getAllCubesListLite"
_CUBES_TTL = 86400  # the table list changes when a table is added or archived; a day is plenty
_FREQUENCY = {1: "Daily", 2: "Weekly", 4: "Biweekly", 6: "Monthly", 7: "Bimonthly", 9: "Quarterly",
              11: "Semi-annual", 12: "Annual", 13: "Every 2 years", 14: "Every 3 years",
              15: "Every 4 years", 16: "Every 5 years", 17: "Every 10 years", 18: "Occasional",
              19: "Occasional Quarterly", 20: "Occasional Monthly", 21: "Occasional Daily"}  # WDS getCodeSets
_WORD_RE = re.compile(r"\w+")
_LATEST_N = 120  # a wide recent window so the series shows the trend; latest period is the headline

# Curated telos-relevant CANSIM vectors, each verified live 2026-07-10. Order is the reply order
# (rank_locally=False keeps it). Each: vector id, hand-written label, unit, and the whole-word
# keywords that select it. Shared keywords (employment / labour) intentionally select several.
_CURATED: list[dict] = [
    {"vector": 2062815, "unit": "Percent", "keywords": ["unemployment", "jobless", "labour", "labor", "lfs"],
     "label": "Canada: Unemployment rate (15 years and over, seasonally adjusted)"},
    {"vector": 2062816, "unit": "Percent", "keywords": ["participation", "participation rate"],
     "label": "Canada: Labour force participation rate (15 years and over, seasonally adjusted)"},
    {"vector": 2062811, "unit": "Thousands", "keywords": ["employment", "employed", "jobs"],
     "label": "Canada: Employment (15 years and over, seasonally adjusted)"},
    {"vector": 2062810, "unit": "Thousands", "keywords": ["labour force", "labor force"],
     "label": "Canada: Labour force (15 years and over, seasonally adjusted)"},
    {"vector": 41690973, "unit": "Index (2002=100)", "keywords": ["cpi", "inflation", "consumer price", "prices"],
     "label": "Canada: Consumer Price Index (CPI), all-items (2002=100)"},
    {"vector": 1, "unit": "Persons", "keywords": ["population", "demographics", "residents"],
     "label": "Canada: Population estimate (quarterly)"},
    {"vector": 65201210, "unit": "Millions of chained 2017 dollars", "keywords": ["gdp", "output", "economy", "growth"],
     "label": "Canada: Real gross domestic product (GDP), chained 2017 dollars"},
]

_BARE_ID_RE = re.compile(r"^v?(\d+)$", re.IGNORECASE)


# Words the lookup route understands: every word of a curated keyword, the country, a year, a
# function word. The lookup is taken only when the query holds nothing else (2026-12-01): "machine
# learning engineer jobs Toronto" held "jobs" and came back as Canada's employment count.
_KNOWN_WORDS = frozenset(w for e in _CURATED for kw in e["keywords"] for w in kw.split()) | {
    "canada", "canadian", "ca"}
_FILLER_WORDS = frozenset({"a", "an", "the", "of", "in", "for", "and", "on", "at", "by", "to"})
_YEAR_RE = re.compile(r"(?:19|20)\d\d")


def _all_known(ql: str) -> bool:
    """Whether every word of the lower-cased query is one the lookup route understands."""
    return all(w in _KNOWN_WORDS or w in _FILLER_WORDS or _YEAR_RE.fullmatch(w)
               for w in _WORD_RE.findall(ql))


def _matches(keyword: str, ql: str) -> bool:
    """Whole-word (or whole-phrase) match of a keyword inside the lower-cased query."""
    return re.search(r"\b" + re.escape(keyword) + r"\b", ql) is not None


def _resolve(query: str) -> list[dict]:
    """Resolve the query to a list of curated vector entries (curated order, deduped).

    A bare vector id ("v2062815" / "2062815") is a passthrough: it returns a synthetic entry
    for that vector even when it is not in the curated map (the full StatCan catalog stays
    reachable). Otherwise, when every word of the query is understood (``_all_known``), every
    curated entry whose keywords appear as whole words in the query is selected. Empty /
    unmatched -> [] (the adapter never invents a vector)."""
    q = (query or "").strip()
    if not q:
        return []
    m = _BARE_ID_RE.match(q)
    if m:
        vid = int(m.group(1))
        curated = next((e for e in _CURATED if e["vector"] == vid), None)
        return [curated] if curated else [{"vector": vid, "unit": "", "keywords": [],
                                           "label": f"StatCan vector v{vid}"}]
    ql = q.lower()
    if not _all_known(ql):
        return []
    return [e for e in _CURATED if any(_matches(k, ql) for k in e["keywords"])]


def _table_parts(product_id: Any) -> tuple[str, str]:
    """(pid_for_url, human_table_code) from a numeric productId. 14100287 -> ('1410028701', '14-10-0287')."""
    pid8 = str(product_id or "").strip()
    if not pid8.isdigit():
        return "", ""
    pid8 = pid8.zfill(8)
    return pid8 + "01", f"{pid8[0:2]}-{pid8[2:4]}-{pid8[4:8]}"


class StatCanWdsAdapter(BaseAPIAdapter):
    name = "statcan_wds"
    needs_credentials = False
    description = (
        "Statistics Canada WDS: official Canadian statistics (labour force, CPI/inflation, "
        "population, real GDP) as a latest-N-period time series, keyless. Two routes: a curated "
        "keyword (unemployment / employment / participation / 'labour force' / cpi / inflation / "
        "population / gdp) or a raw CANSIM vector id ('v41690973') returns one doc = one vector, "
        "full recent series; any other query returns the StatCan TABLES whose title holds every "
        "word (title, table code, frequency, period, how to name it for the numbers). "
        "metadata.route says which ('lookup' / 'keyword'). Canada-specific complement to "
        "worldbank_stats. Telos: labour-market + immigration."
    )
    cache_ttl = 43200  # 12h: LFS/CPI release monthly, population/GDP quarterly
    rank_locally = False  # resolution IS the selection; the BM25 funnel must not drop the bare-id case
    kind = "lookup"
    domains = ["data"]
    regions = ["ca"]
    modes = ["STRUCTURE"]
    url_host = "statcan.gc.ca"

    async def _araw_fetch(self, query: str, limit: int) -> list:
        """Async ``_raw_fetch``: byte-faithful mirror (same URL / body / timeout, same SUCCESS
        gate + pair-up control flow, same None/[] contract), only the shared-http egress swapped for
        its async twin (http.post_json -> await http.apost_json)."""
        entries = _resolve(query)
        if entries:
            body = [{"vectorId": int(e["vector"]), "latestN": _LATEST_N} for e in entries]
            raw = await http.apost_json(DATA_URL, json=body, timeout=20)
            objs: dict[int, dict] = {}
            for item in raw if isinstance(raw, list) else []:
                if isinstance(item, dict) and item.get("status") == "SUCCESS" and isinstance(item.get("object"), dict):
                    obj = item["object"]
                    vid = obj.get("vectorId")
                    if isinstance(vid, int):
                        objs[vid] = obj
            pairs = [(e, objs.get(int(e["vector"]))) for e in entries]
            found = [(e, o) for e, o in pairs if o is not None]
            if found:
                return found
        return await self._akeyword(query, limit)

    async def _acubes(self) -> list[dict]:
        """Every StatCan table (WDS getAllCubesListLite), trimmed, cached for a day."""
        key = cache.make_key(self.name, "cubes", "v1")
        cached = await cache.aget_once(key)
        if cached is not None:
            return cached
        raw = await http.aget_json(CUBES_URL, timeout=30)
        if not isinstance(raw, list):
            return []
        cubes = []
        for c in raw:
            if not isinstance(c, dict) or not c.get("productId") or not c.get("cubeTitleEn"):
                continue
            en, fr = c.get("cubeTitleEn") or "", c.get("cubeTitleFr") or ""
            cubes.append({"pid": c["productId"], "en": en, "fr": fr,
                          "words": sorted(set(_WORD_RE.findall(f"{en} {fr}".lower()))),
                          "start": c.get("cubeStartDate"), "end": c.get("cubeEndDate"),
                          "release": c.get("releaseTime"), "archived": str(c.get("archived")) == "1",
                          "freq": c.get("frequencyCode"), "cansim": c.get("cansimId")})
        if cubes:
            await anyio.to_thread.run_sync(functools.partial(cache.set, key, cubes, ttl=_CUBES_TTL),
                                           limiter=portal.IO_LANE)
        return cubes

    async def _akeyword(self, query: str, limit: int) -> list:
        """Route 2: the tables whose title holds every query word (prefix of a title word)."""
        terms = _WORD_RE.findall((query or "").lower())
        if not terms:
            return []
        hits = [c for c in await self._acubes()
                if all(any(w.startswith(t) for w in c["words"]) for t in terms)]
        hits.sort(key=lambda c: c.get("release") or "", reverse=True)
        hits.sort(key=lambda c: c["archived"])  # stable: current tables first, newest release first within each
        return [{"cube": c} for c in hits[:max(0, int(limit))]]

    def _to_document(self, raw) -> Optional[Document]:
        if isinstance(raw, dict) and "cube" in raw:
            return self._cube_to_doc(raw["cube"])
        if not isinstance(raw, tuple) or len(raw) != 2:
            return None
        entry, obj = raw
        return self._series_to_doc(entry, obj)

    @staticmethod
    def _cube_to_doc(c: dict) -> Optional[Document]:
        """One table from the catalog -> a doc about the table itself (no series fetched)."""
        pid_url, table_code = _table_parts(c.get("pid"))
        if not pid_url:
            return None
        freq = _FREQUENCY.get(c.get("freq")) if isinstance(c.get("freq"), int) else None
        start, end = (c.get("start") or "")[:10], (c.get("end") or "")[:10]
        url = TABLE_URL.format(pid=pid_url)
        lines = [c["en"], f"Table: {table_code}  ·  productId {c['pid']}"]
        if c.get("fr"):
            lines.append(f"Français : {c['fr']}")
        if freq:
            lines.append(f"Frequency: {freq}")
        if start or end:
            lines.append(f"Period: {start or '?'} to {end or '?'}")
        if c.get("release"):
            lines.append(f"Last release: {c['release'][:10]}")
        if c.get("archived"):
            lines.append("Archived (no longer updated)")
        lines += ["", f"Numbers: each series of this table has a vector id (on {url}, or WDS "
                      f"getCubeMetadata with productId {c['pid']}); name statcan_wds with 'v<vector id>'."]
        return Document(
            source="statcan_wds",
            source_id=f"table/{c['pid']}",
            url=url,
            title=c["en"],
            content="\n".join(lines),
            date=to_utc(c.get("release")) if c.get("release") else None,
            tags=["canada", "statistics", table_code],
            metadata={
                "route": "keyword",
                "product_id": c["pid"],
                "table_code": table_code,
                "title_fr": c.get("fr"),
                "frequency": freq,
                "period_start": start or None,
                "period_end": end or None,
                "last_release": c.get("release"),
                "archived": bool(c.get("archived")),
                "cansim_id": c.get("cansim"),
            },
        )

    @classmethod
    def _series_to_doc(cls, entry: dict, obj: dict) -> Optional[Document]:
        """One curated entry + its WDS object -> a time-series doc. Gated on responseStatusCode
        in (0, None): a bad vector (code 4, empty points) returns None."""
        if not isinstance(obj, dict):
            return None
        if obj.get("responseStatusCode") not in (0, None):
            return None
        points = obj.get("vectorDataPoint") or []
        series: dict[str, float] = {}
        latest_release = ""
        for p in points:
            if not isinstance(p, dict):
                continue
            ref = p.get("refPer")
            val = cls._as_float(p.get("value"))
            if ref and val is not None:
                series[str(ref)] = val
                if not latest_release and p.get("releaseTime"):
                    latest_release = p["releaseTime"]
        if not series:
            return None

        periods_desc = sorted(series, reverse=True)
        latest_period = periods_desc[0]
        latest_value = series[latest_period]
        vid = int(entry["vector"])
        unit = entry.get("unit") or ""
        pid_url, table_code = _table_parts(obj.get("productId"))
        url = TABLE_URL.format(pid=pid_url) if pid_url else "https://www150.statcan.gc.ca/t1/wds/rest"

        lines = [entry.get("label") or f"StatCan vector v{vid}",
                 f"Vector: v{vid}  ·  Table: {table_code or '?'}",
                 ""]
        for period in periods_desc:
            lines.append(f"{period}: {cls._fmt_num(series[period])}" + (f" {unit}" if unit else ""))

        return Document(
            source="statcan_wds",
            source_id=f"v{vid}",
            url=url,
            title=entry.get("label") or f"StatCan vector v{vid}",
            content="\n".join(lines),
            date=to_utc(latest_period),
            signals=mk_signal("latest_value", latest_value, kind="engagement",
                              by="statcan_wds/value", unit=unit or None),
            tags=["canada", "statistics"],
            metadata={
                "route": "lookup",
                "vector_id": vid,
                "product_id": obj.get("productId"),
                "table_code": table_code,
                "coordinate": obj.get("coordinate"),
                "unit": unit,
                "latest_release": latest_release,
                "latest_period": latest_period,
                "latest_value": latest_value,
                "series": {p: series[p] for p in periods_desc},
                "raw": jsonsafe(obj),
            },
        )

    async def ahealth_check(self) -> tuple[bool, str]:
        """Probe vector 1 (population) over the last year through the GET twin of the data call; SUCCESS = alive.

        GET, not the POST the fetch path sends (2026-11-18): the exit-node sweep then refetched
        the address a failed probe left with a GET (exit_node._fetch_one) and read 405 as a wall, so a
        probe on the POST-only DATA_URL could never pass on any node (the sweep now refetches
        with the recorded method); from 11-18 03:47 the WDS answered
        OmniSeek's exit 403 (its 「Vérification de sécurité / Security Check」 page) while another exit in
        the same /24 got 200, and the 09:47 sweep that should have looked for such a node could not tell
        one apart. getDataFromVectorByReferencePeriodRange returns the same SUCCESS list shape from the
        same host and WAF, so it certifies the same thing and stays replayable.

        Same 20s budget the fetch paths use, not a tighter one. WDS is genuinely slow (12.2s for a
        plain GET, measured 2026-09-09; 9.5s for this one, 2026-11-18), so a 10s probe declared the
        source dead while the data path it certifies would have waited and succeeded. A probe stricter
        than the operation it stands for does not measure the source, it measures the probe.
        """
        today = date.today()
        url = (f"{REST}/getDataFromVectorByReferencePeriodRange?vectorIds=1"
               f"&startRefPeriod={today.replace(year=today.year - 1, day=1).isoformat()}"
               f"&endReferencePeriod={today.isoformat()}")
        try:
            raw = await http.aget_json(url, timeout=20)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {str(exc)[:80]}"
        if isinstance(raw, list) and raw and isinstance(raw[0], dict) and raw[0].get("status") == "SUCCESS":
            return True, "WDS status SUCCESS"
        return False, "WDS unreachable / non-SUCCESS"

    @staticmethod
    def _as_float(v: Any) -> Optional[float]:
        if v is None or isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return float(v)
        try:
            return float(str(v).strip())
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _fmt_num(v: float) -> str:
        if v == int(v):
            return f"{int(v):,}"
        return f"{v:,.4g}" if abs(v) < 1 else f"{v:,.2f}"

# Registration is automatic via BaseAPIAdapter.__init_subclass__ (no module-tail ceremony).
