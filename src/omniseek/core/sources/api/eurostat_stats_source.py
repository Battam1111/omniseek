"""Eurostat dissemination API: EU official statistics, STRUCTURED.

Eurostat (the EU's statistical office) exposes every dataset as a JSON-stat 2.0 cube,
no auth and no key. OmniSeek's EU-specific macro-statistics STRUCTURE source: the
labour-market, price, output, population, and MIGRATION series the open web can only
narrate, handed back as queryable numbers. Complements worldbank_stats (cross-country,
one number per year) and statcan_wds (Canada) with the EU's harmonised, comparable
series at member-state or EU/euro-area resolution, which matters directly for the
immigration + labour-market telos (unemployment, employment, HICP, residence permits,
citizenship acquisitions, asylum applications).

Two routes behind one query:

(1) LOOKUP, the original structured point lookup keyed on a small curated map of
telos-relevant Eurostat datasets, each with its non-geo dimensions PINNED so the cube
collapses to a single time series. The query convention mirrors worldbank_stats:

    "<GEO> <INDICATOR>"

where GEO is a Eurostat geo code (a 2-letter member state DE / FR / EL, or an aggregate
EU27_2020 / EA20) and INDICATOR is a keyword mapped to one curated dataset. GEO is
OPTIONAL: an omitted geo defaults to EU27_2020 (the EU-27 aggregate). Examples:

    "DE unemployment"        -> Germany, harmonised unemployment rate (une_rt_a)
    "FR inflation"           -> France, HICP annual average rate of change (prc_hicp_aind)
    "asylum applications"    -> EU27_2020, monthly asylum applicants (migr_asyappctzm)

The lookup is taken only when every word after the geo is understood: a word of a curated keyword,
a year or a function word (2026-12-01; "machine learning engineer jobs Toronto" held "jobs" and
came back as the EU employment rate).

(2) KEYWORD, any other query (or one whose lookup brought nothing back):
the dataset search the Eurostat data browser itself uses,
  GET https://ec.europa.eu/eurostat/search-api/generic/languages/en/_autocomplete
      ?collection=dataset&text=<query>
which answers [{code, suggest: {highlightPhrase}}], at most 50, best first (a fixed list:
pageSize and pageNumber are ignored here, probed 2026-12-01), and only datasets whose
title or description holds the words, so a query about something else comes back empty.
Each hit is then described by its SDMX dataflow,
  GET https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/dataflow/ESTAT/<code>?format=JSON
(about 1 s and 3.5 KB each, fetched concurrently): label, description, first and last period,
last data update, observation count. One document = one DATASET and how to name it for the
numbers; no geo is guessed and no series is fetched. Units are per series (the dataset's
own unit dimension), so a keyword document names the unit only for a curated dataset.
Why not the richer ``_search`` of the same API: one of its hits can carry the whole
dimension code list (the Comext trade dataset ds-045409 alone ran past 12 MB and 60 s for
"large language model", probed 2026-12-01), which no page size bounds.

KEY DECODE (why pinning matters). JSON-stat 2.0 returns a flat `value` map keyed by the
LINEARIZED cell index over the `id` dimensions (sizes in `size`), plus a per-dimension
`category.index` (code -> position). By pinning EVERY non-time dimension (geo / sex / age /
unit / na_item / ...) to one code, `size` collapses to [1, 1, ..., N_time]; since every
non-time dimension is size 1 and `time` is last, the linear index EQUALS the time position.
So the decode is: invert `dimension.time.category.index` (period -> pos) and read
`value[pos]` for each period. A wrong or absent pin leaves a dimension with size > 1
(a multi-series cube) whose flat index no longer maps to time alone; that is gated out to
no doc (the "empty value / wrong code" guard in _series_to_doc), never mis-decoded.

Access (keyless REST, GET):
  GET https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/<dataset>
      ?format=JSON&geo=<code>&<pinned dims>
Response: a JSON-stat 2.0 object {version, class, value, id, size, dimension, ...}. A cell
with a status flag (":" not available) is simply ABSENT from the sparse `value` map, so a
missing period is skipped, never read as a zero.

In route 1 one document = one dataset x one geo: the full time series, latest period as the
doc date and the latest value as the engagement-class headline signal. rank_locally=False:
route 1 resolution IS the selection, and route 2 keeps the data browser's own order. Part of
the broad fan-out: route 2 answers a topic query with the datasets about it, or nothing.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

import asyncio

from omniseek.core import http
from omniseek.core.normalize import Document, jsonsafe, mk_signal, to_utc
from omniseek.core.sources.api._base import BaseAPIAdapter

DATA_URL = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{dataset}"
# The human-facing Eurostat databrowser page (canonical, clickable) for a dataset.
PAGE_URL = "https://ec.europa.eu/eurostat/databrowser/view/{dataset}/default/table?lang=en"
SEARCH_URL = "https://ec.europa.eu/eurostat/search-api/generic/languages/en/_autocomplete"
DATAFLOW_URL = "https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/dataflow/ESTAT/{dataset}"
_TAG_RE = re.compile(r"<[^>]+>")
_DEFAULT_GEO = "EU27_2020"  # EU-27 aggregate: the sensible default when the query omits a geo

# Curated telos-relevant Eurostat datasets, each verified live 2026-07-14. Order is the
# reply order (rank_locally=False keeps it), but selection is longest-keyword-first (see
# _resolve_indicator) so a specific phrase wins over a generic one. Each entry:
#   dataset  the Eurostat dataset code
#   filters  the non-geo / non-time dimension PINS that collapse the cube to one series
#            (every one live-verified to yield size == 1 on that dimension)
#   unit     a hand-written human unit label (JSON-stat unit labels are terse codes)
#   label    the human indicator name (geo is prepended at doc-build time)
#   keywords whole-word / whole-phrase selectors matched against the indicator part
_CURATED: list[dict] = [
    {"dataset": "une_rt_a", "filters": {"sex": "T", "age": "Y15-74", "unit": "PC_ACT"},
     "unit": "% of active population", "keywords": ["unemployment", "jobless", "unemployment rate"],
     "label": "Harmonised unemployment rate, annual (age 15-74)"},
    {"dataset": "une_rt_m", "filters": {"s_adj": "SA", "age": "TOTAL", "sex": "T", "unit": "PC_ACT"},
     "unit": "% of active population, seasonally adjusted",
     "keywords": ["monthly unemployment", "unemployment monthly"],
     "label": "Harmonised unemployment rate, monthly (seasonally adjusted)"},
    {"dataset": "lfsi_emp_a", "filters": {"indic_em": "EMP_LFS", "sex": "T", "age": "Y20-64", "unit": "PC_POP"},
     "unit": "% of population aged 20-64", "keywords": ["employment", "employed", "employment rate", "jobs"],
     "label": "Employment rate, annual (age 20-64)"},
    {"dataset": "nama_10_gdp", "filters": {"na_item": "B1GQ", "unit": "CLV20_MEUR"},
     "unit": "chain linked volumes (2020), million EUR",
     "keywords": ["gdp", "real gdp", "output", "economy"],
     "label": "Real gross domestic product (GDP)"},
    {"dataset": "nama_10_pc", "filters": {"na_item": "B1GQ", "unit": "CP_EUR_HAB"},
     "unit": "EUR per capita (current prices)",
     "keywords": ["gdp per capita", "gdp per head", "income per capita"],
     "label": "GDP per capita (current prices)"},
    {"dataset": "prc_hicp_aind", "filters": {"unit": "RCH_A_AVG", "coicop": "CP00"},
     "unit": "annual average rate of change, %",
     "keywords": ["inflation", "hicp", "consumer price", "prices"],
     "label": "HICP inflation, all-items (annual average rate of change)"},
    {"dataset": "demo_pjan", "filters": {"sex": "T", "age": "TOTAL"},
     "unit": "persons", "keywords": ["population", "demographics", "residents", "inhabitants"],
     "label": "Population on 1 January"},
    {"dataset": "migr_resfirst", "filters": {"reason": "TOTAL", "citizen": "TOTAL", "duration": "TOTAL"},
     "unit": "persons", "keywords": ["residence permits", "first residence permits", "permits"],
     "label": "First residence permits issued (all reasons)"},
    {"dataset": "migr_acq", "filters": {"citizen": "TOTAL", "agedef": "COMPLET", "age": "TOTAL", "sex": "T"},
     "unit": "persons",
     "keywords": ["citizenship", "naturalisation", "naturalization", "citizenship acquisition"],
     "label": "Acquisitions of citizenship"},
    {"dataset": "migr_asyappctzm", "filters": {"citizen": "TOTAL", "sex": "T", "applicant": "TOTAL", "age": "TOTAL"},
     "unit": "persons", "keywords": ["asylum", "asylum applications", "asylum applicants", "asylum seekers"],
     "label": "Asylum applicants, monthly (all applicant types)"},
]

# (keyword, entry) pairs sorted longest-keyword-first, so a specific phrase ("gdp per capita")
# is tested before a generic one ("gdp") and wins. Built once at import.
_KEYWORD_INDEX: list[tuple[str, dict]] = sorted(
    ((kw, e) for e in _CURATED for kw in e["keywords"]),
    key=lambda pair: len(pair[0]), reverse=True,
)

# A Eurostat geo code: a 2-letter member state (DE/FR/EL/...), a euro-area/EU aggregate
# (EA20/EU27_2020/EU28), or EEA/EFTA. Used to decide whether the first token is a geo.
_GEO_RE = re.compile(r"^([A-Z]{2}|E[AU]\d+(?:_\d+)?|EEA|EFTA)$")


# Words the lookup route understands: every word of a curated keyword, a year, a function word. The
# lookup is taken only when the indicator part holds nothing else (2026-12-01): "machine learning
# engineer jobs Toronto" held "jobs" and came back as the EU employment rate.
_KNOWN_WORDS = frozenset(w for e in _CURATED for kw in e["keywords"] for w in kw.split())
_FILLER_WORDS = frozenset({"a", "an", "the", "of", "in", "for", "and", "on", "at", "by", "to"})
_YEAR_RE = re.compile(r"(?:19|20)\d\d")
_QUERY_WORD_RE = re.compile(r"[^\W_]+")


def _all_known(text: str) -> bool:
    """Whether every word of ``text`` is one the lookup route understands (``_KNOWN_WORDS``, a year,
    a function word)."""
    return all(w in _KNOWN_WORDS or w in _FILLER_WORDS or _YEAR_RE.fullmatch(w)
               for w in _QUERY_WORD_RE.findall(text.lower()))


def _matches(keyword: str, ql: str) -> bool:
    """Whole-word (or whole-phrase) match of a keyword inside the lower-cased indicator part."""
    return re.search(r"\b" + re.escape(keyword) + r"\b", ql) is not None


def _resolve_indicator(indicator_part: str) -> Optional[dict]:
    """Resolve the indicator part to ONE curated entry, longest matching keyword first.

    Returns the entry whose longest matching keyword is the most specific hit, so
    "gdp per capita" selects nama_10_pc while "gdp" selects nama_10_gdp. No keyword
    match -> None (the adapter never invents a dataset)."""
    ql = (indicator_part or "").strip().lower()
    if not ql:
        return None
    for kw, entry in _KEYWORD_INDEX:
        if _matches(kw, ql):
            return entry
    return None


def _parse_query(query: str) -> Optional[tuple[str, dict]]:
    """Parse "<GEO> <INDICATOR>" into (geo_code, curated_entry).

    The first whitespace token is treated as a geo code when it LOOKS like one
    (_GEO_RE, case-insensitive); otherwise geo defaults to EU27_2020 and the WHOLE
    query is the indicator part. Returns None when the query is empty, the indicator part
    holds a word the lookup does not understand (``_all_known``), or the indicator resolves to
    nothing (so the adapter never fabricates a geo/dataset)."""
    q = (query or "").strip()
    if not q:
        return None
    parts = q.split(None, 1)
    first = parts[0].upper()
    if _GEO_RE.match(first):
        geo = first
        indicator_part = parts[1].strip() if len(parts) > 1 else ""
    else:
        geo = _DEFAULT_GEO
        indicator_part = q
    if not _all_known(indicator_part):
        return None
    entry = _resolve_indicator(indicator_part)
    if entry is None:
        return None
    return geo, entry


class EurostatStatsAdapter(BaseAPIAdapter):
    name = "eurostat_stats"
    needs_credentials = False
    description = (
        "Eurostat dissemination API: EU official statistics (harmonised unemployment, "
        "employment, real GDP, GDP per capita, HICP inflation, population, and the "
        "migration set: first residence permits, citizenship acquisitions, asylum "
        "applicants) as a JSON-stat time series, keyless. Two routes: '<GEO> <INDICATOR>' "
        "(GEO a Eurostat geo code: DE / FR / EU27_2020 / EA20, omitted -> EU27_2020; INDICATOR "
        "a keyword: unemployment / employment / gdp / gdp per capita / inflation / population / "
        "'residence permits' / citizenship / asylum) returns one doc = one dataset x one geo, "
        "full series; any other query is the Eurostat data browser's dataset search, returning "
        "the DATASETS themselves (code, title, description, period, last update, how to name "
        "it for the numbers), no geo guessed. metadata.route says which ('lookup' / 'keyword'). "
        "EU complement to worldbank_stats / statcan_wds. Telos: labour-market + immigration."
    )
    cache_ttl = 43200  # 12h: Eurostat releases are monthly (LFS/HICP) to annual
    rank_locally = False  # resolution IS the selection; at most one doc, do not reorder
    kind = "lookup"
    domains = ["data"]
    regions = ["eu"]
    modes = ["STRUCTURE"]
    url_host = "ec.europa.eu"

    async def _araw_fetch(self, query: str, limit: int) -> list:
        """Async ``_raw_fetch``: byte-faithful mirror (same query parse, same URL /
        params / timeout, same non-dict -> [] contract). ONLY the shared-http egress is
        swapped for its async twin (http.get_json -> await http.aget_json)."""
        parsed = _parse_query(query)
        if parsed is not None:
            geo, entry = parsed
            params = {"format": "JSON", "geo": geo, **entry["filters"]}
            raw = await http.aget_json(DATA_URL.format(dataset=entry["dataset"]), params=params, timeout=20)
            if isinstance(raw, dict):
                return [(entry, geo, raw)]
        return await self._akeyword(query, limit)

    async def _akeyword(self, query: str, limit: int) -> list:
        """Route 2: the data browser's dataset search, each hit described by its SDMX dataflow."""
        if not (query or "").strip():
            return []
        hits = await http.aget_json(SEARCH_URL, params={"collection": "dataset", "text": query}, timeout=15)
        if not isinstance(hits, list):
            return []
        picked: list[tuple[str, str]] = []
        seen: set[str] = set()
        for h in hits:
            code = (h.get("code") or "").strip() if isinstance(h, dict) else ""
            if not code or code in seen:
                continue
            seen.add(code)
            title = _TAG_RE.sub("", ((h.get("suggest") or {}).get("highlightPhrase") or "")).strip()
            picked.append((code, title))
            if len(picked) >= max(1, int(limit)):
                break

        async def _flow(code: str) -> Optional[dict]:
            try:
                js = await http.aget_json(DATAFLOW_URL.format(dataset=code), params={"format": "JSON"},
                                          timeout=15)
            except Exception:  # noqa: BLE001 (the hit stays, described by its title only)
                return None
            return js if isinstance(js, dict) else None

        flows = await asyncio.gather(*(_flow(c) for c, _ in picked))
        return [{"dataset": c, "title": t, "flow": f} for (c, t), f in zip(picked, flows)]

    def _to_document(self, raw) -> Optional[Document]:
        if isinstance(raw, dict) and "dataset" in raw:
            return self._dataset_to_doc(raw)
        if not isinstance(raw, tuple) or len(raw) != 3:
            return None
        entry, geo, js = raw
        return self._series_to_doc(entry, geo, js)

    @classmethod
    def _dataset_to_doc(cls, raw: dict) -> Optional[Document]:
        """One keyword hit (+ its dataflow, or None) -> a doc about the dataset itself."""
        code = raw.get("dataset") or ""
        flow = raw.get("flow") if isinstance(raw.get("flow"), dict) else {}
        ext = flow.get("extension") if isinstance(flow.get("extension"), dict) else {}
        title = (flow.get("label") or raw.get("title") or "").strip()
        if not code or not title:
            return None
        notes = {a.get("type"): (a.get("date") or a.get("title"))
                 for a in (ext.get("annotation") or []) if isinstance(a, dict) and a.get("type")}
        description = (ext.get("description") or "").strip()
        oldest, latest = notes.get("OBS_PERIOD_OVERALL_OLDEST"), notes.get("OBS_PERIOD_OVERALL_LATEST")
        updated = notes.get("UPDATE_DATA")
        curated = next((e for e in _CURATED if e["dataset"].lower() == code.lower()), None)
        if curated:
            how = (f"Numbers: name eurostat_stats with '<GEO> {curated['keywords'][0]}' "
                   f"(e.g. 'DE {curated['keywords'][0]}'), unit {curated['unit']}.")
        else:
            how = ("Numbers: not in this source's curated lookups; the dissemination API "
                   + DATA_URL.format(dataset=code)
                   + "?format=JSON&geo=<GEO> with every other dimension pinned to one code "
                   "(the dataset's dimensions and units are listed on its page).")
        lines = [title, f"Dataset: {code}"]
        if oldest or latest:
            lines.append(f"Period: {oldest or '?'} to {latest or '?'}")
        if updated:
            lines.append(f"Last data update: {updated}")
        if notes.get("OBS_COUNT"):
            lines.append(f"Observations: {notes['OBS_COUNT']}")
        if description:
            lines += ["", description]
        lines += ["", how]
        return Document(
            source="eurostat_stats",
            source_id=f"dataset/{code}",
            url=PAGE_URL.format(dataset=code),
            title=title,
            content="\n".join(lines),
            date=to_utc(updated) if updated else None,
            tags=["eu", code],
            metadata={
                "route": "keyword",
                "dataset": code,
                "label": title,
                "description": description or None,
                "period_oldest": oldest,
                "period_latest": latest,
                "last_update": updated,
                "observations": notes.get("OBS_COUNT"),
                "unit": curated["unit"] if curated else None,
                "lookup_query": f"<GEO> {curated['keywords'][0]}" if curated else None,
                "data_url": DATA_URL.format(dataset=code),
            },
        )

    @classmethod
    def _series_to_doc(cls, entry: dict, geo: str, js: dict) -> Optional[Document]:
        """One curated entry + its JSON-stat cube -> a time-series doc.

        GUARDED: every non-time dimension must have size 1 (a wrong / absent pin leaves a
        size > 1 dimension, so the flat value index no longer maps to time alone) -> None.
        The value map is sparse and position-keyed; since all non-time dims are size 1 and
        time is last, the linear index equals the time position, so we invert the time
        category index and read value[pos] per period. A status-flagged ":" cell is simply
        absent from value, so it is skipped, never read as a zero."""
        if not isinstance(js, dict):
            return None
        ids = js.get("id")
        size = js.get("size")
        if not isinstance(ids, list) or not isinstance(size, list) or len(ids) != len(size):
            return None
        if "time" not in ids:
            return None
        # The "empty value / wrong code" gate: any non-time dimension with size != 1 means a
        # pin was wrong or absent (a multi-series cube), so this decode is invalid -> drop.
        for name, sz in zip(ids, size):
            if name != "time" and sz != 1:
                return None

        dim = js.get("dimension") or {}
        time_index = (((dim.get("time") or {}).get("category") or {}).get("index"))
        if not isinstance(time_index, dict) or not time_index:
            return None
        value = js.get("value")

        # Invert period -> position into position -> period, then read the flat value map.
        pos_to_period: dict[int, str] = {}
        for period, pos in time_index.items():
            try:
                pos_to_period[int(pos)] = str(period)
            except (TypeError, ValueError):
                continue
        series: dict[str, float] = {}
        for pos, period in pos_to_period.items():
            val = cls._as_float(cls._cell(value, pos))
            if val is not None:
                series[period] = val
        if not series:
            return None

        periods_desc = sorted(series, reverse=True)
        latest_period = periods_desc[0]
        latest_value = series[latest_period]
        dataset = entry["dataset"]
        unit = entry.get("unit") or ""
        geo_label = cls._geo_label(dim, geo)
        title = f"{geo_label}: {entry.get('label') or dataset}"

        lines = [title,
                 f"Dataset: {dataset}  ·  Geo: {geo}",
                 ""]
        for period in periods_desc:
            lines.append(f"{period}: {cls._fmt_num(series[period])}" + (f" {unit}" if unit else ""))

        return Document(
            source="eurostat_stats",
            source_id=f"{dataset}/{geo}",
            url=PAGE_URL.format(dataset=dataset),
            title=title,
            content="\n".join(lines),
            date=cls._parse_date(latest_period),
            signals=mk_signal("latest_value", latest_value, kind="engagement",
                              by="eurostat_stats/value", unit=unit or None),
            tags=[t for t in ("eu", geo, dataset) if t],
            metadata={
                "route": "lookup",
                "dataset": dataset,
                "geo": geo,
                "geo_label": geo_label,
                "filters": dict(entry.get("filters") or {}),
                "unit": unit,
                "label": entry.get("label"),
                "latest_period": latest_period,
                "latest_value": latest_value,
                "n_periods": len(series),
                "series": {p: series[p] for p in periods_desc},
                "raw": jsonsafe(js),
            },
        )

    async def ahealth_check(self) -> tuple[bool, str]:
        """Probe une_rt_a for geo=DE (fully pinned): a JSON-stat body with a non-empty value
        map = alive."""
        try:
            raw = await http.aget_json(
                DATA_URL.format(dataset="une_rt_a"),
                params={"format": "JSON", "geo": "DE", "sex": "T", "age": "Y15-74", "unit": "PC_ACT"},
                timeout=10)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {str(exc)[:80]}"
        if isinstance(raw, dict) and raw.get("value"):
            return True, "eurostat JSON-stat value present"
        return False, "eurostat unreachable / empty value"

    # ---------------------------------------------------------------- pure helpers
    @staticmethod
    def _cell(value: Any, pos: int) -> Any:
        """Read one cell from the JSON-stat value map, which is EITHER a position-keyed dict
        ({"0": 3.2, ...}) OR a dense list ([3.2, ...]). A missing / out-of-range cell -> None."""
        if isinstance(value, dict):
            return value.get(str(pos))
        if isinstance(value, list):
            return value[pos] if 0 <= pos < len(value) else None
        return None

    @staticmethod
    def _geo_label(dim: dict, geo: str) -> str:
        """Human geo name from the response's geo dimension label map, falling back to the code."""
        labels = (((dim.get("geo") or {}).get("category") or {}).get("label")) or {}
        val = labels.get(geo) if isinstance(labels, dict) else None
        return val or geo

    @staticmethod
    def _parse_date(period: str) -> Optional[datetime]:
        """Parse a Eurostat time key: annual "2024", monthly "2024-06", daily "2024-06-01",
        quarterly "2024-Q2", or SDMX-style "2024M06" / "2024Q2". None if unparseable."""
        p = str(period).strip()
        dt = to_utc(p)
        if dt is not None:
            return dt
        m = re.match(r"^(\d{4})-?Q([1-4])$", p)
        if m:
            return to_utc(datetime(int(m.group(1)), (int(m.group(2)) - 1) * 3 + 1, 1))
        m = re.match(r"^(\d{4})M(\d{2})$", p)
        if m:
            return to_utc(datetime(int(m.group(1)), int(m.group(2)), 1))
        return None

    @staticmethod
    def _as_float(v: Any) -> Optional[float]:
        """A numeric cell -> float; None / null / a ":" status flag / non-numeric -> None
        (a missing observation must never become a 0)."""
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
        """Render without a trailing '.0' on whole numbers (counts stay integers; rates keep
        their decimals)."""
        if v == int(v):
            return f"{int(v):,}"
        return f"{v:,.4g}" if abs(v) < 1 else f"{v:,.2f}"

# Registration is automatic via BaseAPIAdapter.__init_subclass__ (no module-tail ceremony).
