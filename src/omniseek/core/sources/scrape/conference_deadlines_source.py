"""Conference deadlines — computer science submission deadline tracker via ccfddl.

Phase 4 (2026-05-28). A PhD student's calendar is ruled by submission
deadlines; missing a window costs months. ccfddl (ccf-deadlines, an actively
maintained community project) publishes a single compiled YAML covering 391
CS conferences in ten areas (2026-12-24) with per-edition timelines.

Source: https://ccfddl.github.io/conference/allconf.yml (it redirects to
ccfddl.com; 715KB YAML). Each conference entry:
    title, description, sub (area), rank{ccf,core,thcpl}, dblp,
    confs: [{year, id, link, timeline:[{abstract_deadline, deadline}],
             timezone, date, place}]

A query searches every area; an empty query lists the AI area (63 venues: NeurIPS,
ICML, ICLR, CVPR, ACL, ...), the rest being reached by words or by the ``area``
filter. Until 2026-12-24 only the AI area was read, so CRYPTO or CCS came back as
nothing found. Each conference is ranked by its **nearest upcoming deadline**.
Conferences whose latest known deadline has passed (awaiting next CFP) sort last
but still appear, so the venue is visible.

A deadline is written in the edition's own ``timezone`` (AoE for most). It is read
in that zone, shown in it and in UTC; it used to be read as UTC, 12 hours early for
AoE and 8 hours late for UTC+8.

Requires PyYAML.
"""

from __future__ import annotations

import functools
import logging
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
import yaml

from omniseek.core import cache, diag, http, portal
from omniseek.core.normalize import Document, jsonsafe, keyword_score_filter
from omniseek.core.sources._base import SourceBase, aparse

logger = logging.getLogger(__name__)

YAML_URL = "https://ccfddl.github.io/conference/allconf.yml"
TIMEOUT = 25
USER_AGENT = "Mozilla/5.0 (compatible; OmniSeek/0.1)"
CACHE_TTL = 21600  # 6h — deadlines change infrequently
CACHE_SLOT = "every-area"   # the kept copy; "all" was the AI area alone

# The areas of ccfddl's own https://ccfddl.com/conference/types.yml (read 2026-12-24), its codes and names.
AREAS = {
    "AI": "Artificial Intelligence 人工智能",
    "DS": "Computer Architecture / Parallel Programming / Storage 计算机体系结构/并行与分布计算/存储系统",
    "NW": "Computer Networks 计算机网络",
    "SC": "Network and System Security, Cryptography 网络与信息安全 密码学",
    "SE": "Software Engineering / Operating Systems / Programming Languages 软件工程/系统软件/程序设计语言",
    "DB": "Database / Data Mining / Information Retrieval 数据库/数据挖掘/内容检索",
    "CT": "Computing Theory 计算机科学理论",
    "CG": "Computer Graphics and Multimedia 计算机图形学与多媒体",
    "HI": "Human-Computer Interaction 人机交互与普适计算",
    "MX": "Interdisciplinary and Emerging 交叉/综合/新兴",
}
DEFAULT_AREA = "AI"   # what an empty query lists

# Deadline timestamps look like "2025-05-28 20:00:00" (occasionally "TBD"/missing)
_DEADLINE_FMT = "%Y-%m-%d %H:%M:%S"


def _zone(name: Optional[str]) -> tzinfo:
    """The zone a ccfddl ``timezone`` names: "AoE", "UTC-7", "UTC+8", "UTC", "PT". Unknown → UTC."""
    n = str(name or "").strip().upper()
    if n == "AOE":
        return timezone(timedelta(hours=-12), "AoE")
    if n in ("PT", "PST", "PDT"):
        try:
            return ZoneInfo("America/Los_Angeles")
        except ZoneInfoNotFoundError:   # no zone database on this machine
            return timezone(timedelta(hours=-8), "PT")
    m = re.fullmatch(r"(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", n)
    if m:
        off = timedelta(hours=int(m[2]), minutes=int(m[3] or 0))
        return timezone(-off if m[1] == "-" else off, n.replace(" ", ""))
    return timezone.utc


def _parse_deadline(s: Optional[str], zone: tzinfo = timezone.utc) -> Optional[datetime]:
    if not s or not isinstance(s, str):
        return None
    s = s.strip()
    if not s or s.lower() in ("tbd", "tba", "none"):
        return None
    for fmt in (_DEADLINE_FMT, "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=zone)
        except ValueError:
            continue
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Filter tokens this source reads out of the query (what translate_filters writes; a caller may type
# them too): area:SC|CT  ccf:A|B  core:A*|A  deadline:2026-01-01..2026-06-30 (either side may be empty)
# upcoming:true. They select over the whole ccfddl list after it is fetched (no upstream query).
_TOKEN_RE = re.compile(r"(?:^|\s)(area|ccf|core|deadline|upcoming):(\S+)", re.IGNORECASE)


def _split_filters(query: str) -> tuple[str, dict]:
    preds: dict = {}
    for m in _TOKEN_RE.finditer(query or ""):
        preds[m.group(1).lower()] = m.group(2)
    return _TOKEN_RE.sub(" ", query or "").strip(), preds


def _keep(doc: Document, preds: dict) -> bool:
    md = doc.metadata or {}
    if "area" in preds and str(md.get("area") or "").upper() not in {
            v.upper() for v in preds["area"].split("|")}:
        return False
    if "ccf" in preds and str(md.get("ccf_rank") or "N").upper() not in {
            v.upper() for v in preds["ccf"].split("|")}:
        return False
    if "core" in preds and str(md.get("core_rank") or "").upper() not in {
            v.upper() for v in preds["core"].split("|")}:
        return False
    if "upcoming" in preds and bool(md.get("is_upcoming")) != (preds["upcoming"].lower() == "true"):
        return False
    if "deadline" in preds:
        lo, _, hi = preds["deadline"].partition("..")
        d = doc.date.date().isoformat() if doc.date else None
        if d is None or (lo and d < lo) or (hi and d > hi):
            return False
    return True


class ConferenceDeadlinesAdapter(SourceBase):
    name = "conference_deadlines"
    needs_credentials = False
    description = (
        "Computer science conference submission deadlines (ccfddl, about 390 venues in ten areas): "
        "AI (NeurIPS / ICML / ICLR / CVPR / ACL / AAAI), security and cryptography (CRYPTO / CCS / NDSS), "
        "systems, networks, software, databases, theory, graphics, HCI; ranked by nearest upcoming "
        "deadline with CCF/CORE rank + location. An empty query lists the AI area only"
    )

    # Source spec (omniseek.core.filters). All fields select over the fetched ccfddl list (the
    # query tokens above); the date is the shown edition's submission deadline.
    filters = {
        "area": {"type": "keyword", "ops": ["eq", "any"], "values": list(AREAS), "doc_key": "metadata.area",
                 "desc": "ccfddl area: " + "; ".join(f"{k} = {v}" for k, v in AREAS.items())},
        "ccf": {"type": "keyword", "ops": ["eq", "any"], "values": ["A", "B", "C", "N"],
                "doc_key": "metadata.ccf_rank", "desc": "CCF rank (N = not ranked)"},
        "core": {"type": "keyword", "ops": ["eq", "any"], "doc_key": "metadata.core_rank",
                 "desc": "CORE rank such as A*, A, B"},
        "deadline": {"type": "date", "ops": ["eq", "gte", "lte", "range"], "doc_key": "date",
                     "desc": "submission deadline of the shown edition, its day in UTC (nearest upcoming, else latest past)"},
        "upcoming": {"type": "bool", "ops": ["eq"], "doc_key": "metadata.is_upcoming",
                     "desc": "true = the deadline is still ahead"},
    }
    coverage = {"since": None, "until": None, "gaps": ["computer science only (ccfddl's list)"],
                "note": "one edition per venue: the nearest upcoming deadline, else the latest past one"}
    samples = [{"query": "", "filters": {"ccf": "A", "upcoming": True}},
               {"query": "NeurIPS"}]

    def translate_filters(self, query: str, clauses: list) -> str:
        """Append the filters as this source's query tokens (area: ccf: core: deadline: upcoming:)."""
        from omniseek.core.filters import Unsupported
        toks = []
        for c in clauses:
            if c.field in ("area", "ccf", "core"):
                vals = [c.value] if c.op == "eq" else list(c.value)
                if any(" " in str(v) or "|" in str(v) for v in vals):
                    raise Unsupported(c.field, "a value with a space or | cannot be sent")
                toks.append(f"{c.field}:{'|'.join(str(v) for v in vals)}")
            elif c.field == "deadline":
                toks.append(f"deadline:{c.lo.isoformat() if c.lo else ''}..{c.hi.isoformat() if c.hi else ''}")
            elif c.field == "upcoming":
                toks.append(f"upcoming:{'true' if c.value else 'false'}")
            else:
                raise Unsupported(c.field)
        return " ".join([(query or "").strip(), *toks]).strip()

    async def _afetch_confs(self) -> list[dict]:
        """The whole ccfddl list, kept CACHE_TTL. The disk cache read and write run on a worker thread;
        the fetch is ``http.aget`` (shared pool + SSRF guard + cache_only + the 30MB cap; the 715KB
        YAML is far under it). ``http.aget`` keeps follow_redirects=True (client-level) and takes the SAME omniseek UA
        + timeout. It handles the HTTP failure branch itself (non-2xx / timeout / SSRF / oversize
        -> None + its own diag.note under the "http.get" label), so this returns [] on None; a
        200-but-unparseable YAML is the ONE failure http.aget can't see, so it keeps this source's
        own diag.note("conference_deadlines.fetch"). ``yaml.safe_load`` runs on the CPU lane (the
        pure-Python yaml scanner kept the loop busy for ~0.8 s here)."""
        key = cache.make_key("conference_deadlines", CACHE_SLOT)
        cached = await cache.aget_once(key)  # disk read OFF loop
        if cached is not None:
            return cached
        resp = await http.aget(YAML_URL, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        if resp is None:
            return []  # http.aget already logged + diag.note'd the egress failure
        try:
            data = await aparse(len(resp.content), yaml.safe_load, resp.content)
        except Exception as exc:  # noqa: BLE001
            logger.warning("conference_deadlines: parse failed: %s", exc)
            diag.note("conference_deadlines.fetch", url=YAML_URL, status=resp.status_code, exc=exc)
            return []
        if not isinstance(data, list):
            return []
        confs = [c for c in data if isinstance(c, dict) and c.get("title")]
        await anyio.to_thread.run_sync(  # disk write OFF loop
            functools.partial(cache.set, key, confs, ttl=CACHE_TTL), limiter=portal.IO_LANE)
        return confs

    def _best_edition(self, conf: dict) -> Optional[tuple[dict, Optional[datetime], bool]]:
        """Pick the edition to surface: nearest upcoming deadline, else latest past.

        Returns (edition, deadline_dt, is_upcoming) or None if no parseable
        deadline anywhere.
        """
        now = _now()
        upcoming: list[tuple[datetime, dict]] = []
        past: list[tuple[datetime, dict]] = []
        for ed in conf.get("confs") or []:
            zone = _zone(ed.get("timezone"))
            for tl in ed.get("timeline") or []:
                dl = _parse_deadline(tl.get("deadline"), zone)
                if dl is None:
                    continue
                (upcoming if dl >= now else past).append((dl, ed))
        if upcoming:
            dl, ed = min(upcoming, key=lambda x: x[0])  # soonest future
            return ed, dl, True
        if past:
            dl, ed = max(past, key=lambda x: x[0])       # most recent past
            return ed, dl, False
        return None

    async def asearch(self, query: str, limit: int = 10) -> list[Document]:
        """The async omniseek_search fan-out awaits this directly: the one YAML fetch costs a coroutine, not a
        thread. Everything after it (the best-edition pick per conference, the document build, the
        upcoming-first sort, the BM25 ``keyword_score_filter``) is pure CPU and stays on the loop."""
        words, preds = _split_filters(query)
        confs = await self._afetch_confs()
        if not words and "area" not in preds:
            confs = [c for c in confs if c.get("sub") == DEFAULT_AREA]
        docs: list[Document] = []
        for conf in confs:
            best = self._best_edition(conf)
            if not best:
                continue
            ed, dl, is_upcoming = best
            doc = self._to_document(conf, ed, dl, is_upcoming)
            if doc:
                docs.append(doc)

        # Default order: upcoming first (soonest deadline ascending), then past
        # editions after (also by date — recent past nearest the boundary).
        far_future = datetime.max.replace(tzinfo=timezone.utc)
        docs.sort(key=lambda d: (0 if d.metadata.get("is_upcoming") else 1,
                                 d.date or far_future))

        if preds:
            docs = [d for d in docs if _keep(d, preds)]
        docs = keyword_score_filter(docs, words)
        return docs[:limit]

    async def afetch_url(self, url: str) -> Optional[Document]:
        # Aggregator of conference deadlines — no per-URL resolution.
        return None

    async def ahealth_check(self) -> tuple[Optional[bool], str]:
        # SAME key _afetch_confs reads: while the YAML is cached, _afetch_confs answers from the cache
        # and asks ccfddl nothing, so this check verifies nothing (None).
        ck = cache.make_key("conference_deadlines", CACHE_SLOT)
        hit = await anyio.to_thread.run_sync(cache.get, ck, limiter=portal.IO_LANE)  # disk read OFF loop
        if hit is not None:
            return None, "not probed (the ccfddl YAML is still cached; it is fetched again when it expires)"
        confs = await self._afetch_confs()
        if not confs:
            return False, "no conferences parsed from ccfddl YAML"
        upcoming = 0
        for c in confs:
            b = self._best_edition(c)
            if b and b[2]:
                upcoming += 1
        return True, f"OK ({len(confs)} conferences; {upcoming} with upcoming deadlines)"

    def _to_document(self, conf: dict, ed: dict, deadline: Optional[datetime],
                     is_upcoming: bool) -> Optional[Document]:
        title = conf.get("title") or "(conf)"
        year = ed.get("year")
        rank = conf.get("rank") or {}
        ccf = rank.get("ccf")
        core = rank.get("core")

        # Find the abstract deadline paired with the chosen final deadline
        abstract_dl = None
        zone = _zone(ed.get("timezone"))
        for tl in ed.get("timeline") or []:
            if _parse_deadline(tl.get("deadline"), zone) == deadline:
                abstract_dl = tl.get("abstract_deadline")
                break
        area = str(conf.get("sub") or "")

        days_left = None
        if deadline and is_upcoming:
            days_left = (deadline - _now()).days

        lines = []
        rank_bits = []
        if ccf:
            rank_bits.append(f"CCF-{ccf}")
        if core:
            rank_bits.append(f"CORE-{core}")
        if rank_bits:
            lines.append("Rank: " + " / ".join(rank_bits))
        if is_upcoming:
            dl_str = (f"{deadline:%Y-%m-%d %H:%M} {ed.get('timezone') or 'UTC'}"
                      f" ({deadline.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC)") if deadline else "?"
            lines.append(f"⏰ Submission deadline: {dl_str}"
                         + (f"  ({days_left} days left)" if days_left is not None else ""))
        else:
            dl_str = deadline.strftime("%Y-%m-%d") if deadline else "?"
            lines.append(f"Last known deadline: {dl_str} (passed — awaiting next CFP)")
        if abstract_dl:
            lines.append(f"Abstract deadline: {abstract_dl} {ed.get('timezone') or ''}".rstrip())
        if ed.get("date"):
            lines.append(f"Conference: {ed.get('date')}")
        if ed.get("place"):
            lines.append(f"Location: {ed.get('place')}")
        if area in AREAS:
            lines.append(f"Area: {AREAS[area]}")
        if conf.get("description"):
            lines.append(f"\n{conf.get('description')}")

        link = ed.get("link") or ""
        # source_id stable per edition
        source_id = ed.get("id") or f"{title}-{year}"

        status = "upcoming" if is_upcoming else "past"
        title_str = f"{title} {year}" + (f" — deadline in {days_left}d" if days_left is not None else f" — {status}")

        return Document(
            source="conference_deadlines",
            source_id=str(source_id),
            url=link or f"https://ccfddl.github.io/conference/{title.lower()}",
            title=title_str,
            content="\n".join(lines),
            author=None,
            date=deadline,
            tags=[title] + ([area] if area else [])
                 + ([f"CCF-{ccf}"] if ccf else [])
                 + ([f"CORE-{core}"] if core else [])
                 + (["upcoming"] if is_upcoming else ["past"]),
            metadata={
                "conference": title,
                "year": year,
                "area": area,
                "ccf_rank": ccf,
                "core_rank": core,
                "is_upcoming": is_upcoming,
                "days_left": days_left,
                "place": ed.get("place"),
                "conf_date": ed.get("date"),
                "raw": jsonsafe(conf),
            },
        )


from omniseek.core.fetcher import register_adapter

register_adapter(ConferenceDeadlinesAdapter())
