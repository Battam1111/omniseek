"""Paper enrichment — a THIN, keyless, mechanical primitive. No judgment.

Signals a per-paper lookup wants but the field-MAP tools (field_skeleton) do not give cleanly
on a SINGLE id (verified gaps):
  • Open-access FULL-TEXT PDF: arXiv is always OA (build the pdf url directly); real DOIs are
    resolved via Unpaywall (best_oa_location.url_for_pdf). This turns a citation node from
    "abstract only" into "readable full text" — which is why we did NOT bolt on a synthesis
    engine (e.g. PaperQA2): the AGENT fetches the PDF and synthesizes. Minimal code, max agent.
  • INTEGRITY: is the paper retracted / flagged? Crossref carries the Retraction Watch feed in
    a work's ``updated-by`` array (types: retraction / expression_of_concern / correction / …).
  • CITATION COUNT for ONE paper: read from the call already made. DOI from the Crossref message
    (is-referenced-by-count, free), arXiv from one bounded cached S2 call (citationCount). This is
    the paper's natural home for the count, so an agent need not repurpose the field-map tool for it.

This reports facts only. The AGENT decides when to enrich (before reading → get the PDF;
before trusting a high-stakes cite → check integrity) and what to do with the result.
"""

from __future__ import annotations

import functools
import logging
import re
import urllib.parse

import anyio

from omniseek.core import auth, cache, http, portal
from omniseek.core.recall import graph

logger = logging.getLogger(__name__)

# Vocabulary this tap MINTS (vocabulary-by-minting, design section 3), declared on the tap + folded
# into ``graph.declared_vocabulary``. enrich is the per-paper integrity/OA primitive, so it enriches
# a WORK node with the facts it resolves (retraction flag, is_oa, doi, citation count) and — when a
# venue is known — a ``published_in`` edge (work → venue). The venue arm is the tap's DECLARED
# vocabulary; enrich's current Crossref/Unpaywall/arXiv records carry no OpenAlex venue id, so it is
# forward-looking (the design's phase-2 published_in home is paper_enrich / OA primary_location), the
# same "declared ⊇ minted-on-every-path" shape cartographer uses. Do NOT store doc<->work same_as
# here: that is DERIVED at query time from external_ids (graph.py ``_derived_id_eq_edges``); storing
# it would double-book.
GRAPH_MINTS = {
    "kinds": ["work", "venue"],
    "edge_types": ["published_in"],
    "methods": ["api:openalex"],
}
graph.register_mints("enrich", kinds=GRAPH_MINTS["kinds"],
                     edge_types=GRAPH_MINTS["edge_types"], methods=GRAPH_MINTS["methods"])

# Contact for the polite pools (Unpaywall ?email=, Crossref ?mailto=, our UA). Host-injected;
# never a hardcoded personal address (see auth.contact_email).
_MAIL = auth.contact_email()
_UA = f"omniseek/0.1 (mailto:{_MAIL}; paper enrichment)"
_TIMEOUT = 20
_MAX_IDS = 200   # one arXiv request and one S2 batch (at most 500 ids) for all of them; the rest is answered as not asked

# Cache TTLs. A COMPLETE observation (every backend answered) is durable for a day; a DEGRADED one (a
# backend was UNREACHABLE, so a None means "not fetched", NOT "genuinely absent") caches only briefly,
# so a transient S2 / Crossref / Unpaywall blip SELF-HEALS on the next call instead of poisoning the
# paper's count / OA / integrity for 24h. _TTL_DEGRADED aligns with the S2 breaker window (_s2 = 120s):
# while a backend is down the breaker short-circuits the re-fetch, so this never hammers it.
_TTL_OK = 24 * 3600
_TTL_DEGRADED = 120

# arXiv has no machine retraction feed; an author withdrawal is announced in prose, by convention
# the word "withdrawn" in the comment / title / abstract (e.g. "This paper has been withdrawn by
# the author"). Word-boundary anchored so it never trips on "withdrawnness"-style substrings.
_ARXIV_WITHDRAWN_RE = re.compile(r"\bwithdrawn\b", re.I)

# arXiv id with explicit context (arxiv:/abs/pdf//10.48550/arxiv.) OR a bare YYMM.NNNNN.
# A DOI always starts with "10." so it can never hit the bare branch → no false positives.
_ARXIV_CTX_RE = re.compile(r"(?:arxiv[:/.]|abs/|pdf/|10\.48550/arxiv\.)(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
_ARXIV_BARE_RE = re.compile(r"^(\d{4}\.\d{4,5})(?:v\d+)?$")

# Crossref ``updated-by`` notice types that signal an integrity event.
_INTEGRITY_TYPES = {"retraction", "expression_of_concern", "correction",
                    "erratum", "removal", "withdrawal"}
_RETRACTED_TYPES = {"retraction", "removal", "withdrawal"}

# FIXED-API host allowlist (the SSRF hardening for the STRUCTURE resolver route, attack-3): these
# resolvers are reached with a candidate-page-parsed DOI / arXiv id, so the id is attacker-
# influenceable. _aget_json pins the request to one of these trusted hosts AND refuses redirects (a
# 3xx is the attack signal — these APIs return 200 JSON; a redirect -> resolution failure). Three
# independent constraints hold together: the id regex constrains the path, the allowlist constrains
# the host, follow_redirects=False constrains the redirect. (Not full safe_fetch: these are fixed
# trusted hosts with pooled keep-alive, not arbitrary attacker hosts.)
_API_HOSTS = frozenset({"api.unpaywall.org", "api.crossref.org", "arxiv.org"})


class _OffAllowlistHost(ValueError):
    """A resolver URL whose host is not in _API_HOSTS (a candidate-influenced id redirected /
    pointed off-host). _aget_json raises this; the callers' except returns the empty record."""


def _arxiv_id(s: str) -> str | None:
    s = (s or "").strip()
    m = _ARXIV_CTX_RE.search(s) or _ARXIV_BARE_RE.match(s)
    return m.group(1) if m else None


def _doi(s: str) -> str | None:
    s = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", (s or "").strip(), flags=re.I)
    return s if s.startswith("10.") else None


def _canonical_key(raw: str) -> str:
    """The CANONICAL cache identity of a paper, so every reference form collapses to ONE cache row.
    A bare arXiv id, its arXiv-DOI (10.48550/arXiv.<id>), an /abs//pdf/ url and "arxiv:<id>" all
    denote the SAME paper and MUST share a row: keying on the raw string let a transient-null cached
    under one form coexist with a real value under another (the 2026-07-10 citation-count split) and
    re-fetched the same paper N times. arXiv is resolved BEFORE DOI because _arxiv_id already treats
    the arXiv-DOI as arXiv (the enrich arXiv branch does the same), so both map to arxiv:<id>."""
    ax = _arxiv_id(raw)
    if ax:
        return f"arxiv:{ax}"
    doi = _doi(raw)
    if doi:
        return f"doi:{doi.lower()}"
    return f"raw:{(raw or '').strip().lower()}"


async def _aget_json(url: str) -> dict:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host not in _API_HOSTS:
        raise _OffAllowlistHost(f"resolver host {host!r} not in the fixed-API allowlist")
    # Route through the shared pooled http client (keep-alive reuse to api.unpaywall.org /
    # api.crossref.org instead of a fresh TCP+TLS handshake per id; behind the size cap +
    # cache_only egress guard). follow_redirects=False is passed PER CALL to override the pooled
    # client's client-level follow_redirects=True: these APIs answer 200 JSON, so a 3xx is the
    # off-host redirect attack (attack-3) — refuse it, keeping the host pin + id regex + redirect
    # refusal as three independent SSRF constraints. The enrich _UA carries the mailto courtesy
    # contact unpaywall/crossref expect (their mailto/email params already ride the url query).
    # http.aget_json returns None on failure; re-raise so the callers' except returns the empty record.
    d = await http.aget_json(url, headers={"User-Agent": _UA}, timeout=_TIMEOUT, follow_redirects=False)
    if d is None:
        raise RuntimeError(f"resolver request failed or returned no JSON: {url}")
    return d


async def _aunpaywall(doi: str) -> dict:
    try:
        d = await _aget_json(f"https://api.unpaywall.org/v2/{urllib.parse.quote(doi)}?email={_MAIL}")
        loc = d.get("best_oa_location") or {}
        # is_oa is UNPAYWALL's verdict (oa_by), read from license metadata and the copies it has
        # found: a publisher page that shows a chapter free without an open license can still be
        # "closed" here (2026-10-20: 10.1007/978-3-031-68397-8_11, a CRYPTO 2024 chapter
        # Springer labels "open access", © IACR, no license in Crossref; Unpaywall and OpenAlex both
        # say closed). False means "no free copy known to Unpaywall", not "unreadable".
        return {"is_oa": bool(d.get("is_oa")), "pdf_url": loc.get("url_for_pdf"),
                "oa_url": loc.get("url"), "oa_host": loc.get("host_type"),
                "oa_status": d.get("oa_status"), "oa_by": "unpaywall"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("unpaywall %s: %s", doi, exc)
        return {"is_oa": None, "pdf_url": None, "oa_by": "unpaywall"}


async def _aintegrity(doi: str) -> dict:
    try:
        d = (await _aget_json(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}?mailto={_MAIL}"))["message"]
        notices = sorted({u.get("type") for u in (d.get("updated-by") or []) if u.get("type")}
                         & _INTEGRITY_TYPES)
        # The citation count rides the SAME Crossref message we already fetched (no extra HTTP):
        # is-referenced-by-count is Crossref's citation count, used identically by crossref_source.
        return {"retracted": bool(set(notices) & _RETRACTED_TYPES), "notices": notices,
                "citation_count": d.get("is-referenced-by-count")}
    except Exception as exc:  # noqa: BLE001
        logger.warning("crossref integrity %s: %s", doi, exc)
        return {"retracted": None, "notices": [], "citation_count": None}


async def _aarxiv_integrity(axs: list[str]) -> dict[str, dict]:
    """arXiv integrity of several papers, one OAI-PMH record each (arxiv_source.arecord, through the
    arXiv gate; the legacy API's batched id_list lookup has answered 403 since 2026-12-02): a withdrawal
    marker (author-announced in prose) and, when a preprint carries a published-journal DOI, that DOI
    routed through the SAME Crossref / Retraction-Watch path the DOI branch uses. arXiv has no machine
    retraction feed, so a withdrawal is detected from the comment / title / abstract. Each id is already
    regex-constrained by _arxiv_id() (\\d{4}\\.\\d{4,5}); a paper the lookup did not answer is the
    honest "not checked" record (network / parse failure too)."""
    from omniseek.core.sources.api import arxiv_source

    out = {ax: {"retracted": None, "notices": [], "note": "arxiv: not checked"} for ax in axs}
    entries = []
    for ax in axs:
        try:
            e = await arxiv_source.arecord(ax)
        except Exception as exc:  # noqa: BLE001 — failure → honest "not checked", never raise
            logger.warning("arxiv integrity %s: %s", ax, exc)
            continue
        if e is not None:
            entries.append(e)

    async def one(ax: str, e) -> None:
        # Withdrawal is announced in prose (comment is the canonical home; title/abstract as backup).
        blob = " ".join(filter(None, (e.get("arxiv_comment"), e.get("title"), e.get("summary"))))
        # The prose withdrawal marker is a FACT surfaced as a NOTICE for the agent to judge, NOT a
        # retraction verdict: a regex on prose would false-positive on "not withdrawn" or a paper
        # that merely discusses withdrawal. The authoritative ``retracted`` boolean comes ONLY from
        # the published-journal DOI's Crossref / Retraction-Watch record when the preprint has one;
        # arXiv has no machine retraction feed, so an arXiv-only paper stays retracted=None (the
        # notice still carries the marker, so a genuinely withdrawn arXiv-only paper is visible).
        notices = ["arxiv_withdrawn"] if _ARXIV_WITHDRAWN_RE.search(blob) else []
        journal_doi = _doi(e.get("arxiv_doi") or "")
        if journal_doi:
            di = await _aintegrity(journal_doi)
            out[ax] = {"retracted": di.get("retracted"),
                       "notices": sorted(set(notices) | set(di.get("notices") or [])),
                       "note": f"arxiv: marker noted + journal-doi {journal_doi} checked",
                       "journal_doi": journal_doi}
        else:
            out[ax] = {"retracted": None, "notices": notices,
                       "note": "arxiv: withdrawal marker noted (arxiv-only; no authoritative retraction feed)"
                               if notices else "arxiv: checked (arxiv-only; no journal DOI, no marker)"}

    async with anyio.create_task_group() as tg:
        for e in entries:
            ax = _arxiv_id(e.get("id") or "")
            if ax in out:
                tg.start_soon(one, ax, e)
    return out


def _work_node_id(rec: dict) -> str | None:
    """The graph work-node id for an enrich record, using the SAME id-namespace scheme graph.py's
    doc->work id_eq derivation mints (``work:arxiv:{id}`` / ``work:doi:{doi}``) so this node JOINS the
    same world entity a retrieved doc points at (never a synthetic canonical id — that would BE the
    entity-resolution trap). arXiv records key on the BARE arXiv id (matching graph.py's
    ``work:arxiv:{arxiv_id}``); DOI records key on the lowercased DOI (matching ``work:doi:{doi}``).
    None for an error record or one with no usable id."""
    if not isinstance(rec, dict) or rec.get("error"):
        return None
    if rec.get("kind") == "arxiv":
        ax = _arxiv_id(rec.get("id") or "")
        return f"work:arxiv:{ax}" if ax else None
    doi = rec.get("doi")
    return f"work:doi:{str(doi).strip().lower()}" if doi else None


def _graph_tap(rec: dict) -> None:
    """FAIL-OPEN graph write tap (design section 6): after a successful enrich, upsert the paper's
    WORK node with the facts this primitive resolved — retracted flag, is_oa, doi, citation count —
    through the single-writer queue. NEVER raises (a tap failure must not break enrich); NO-OP when
    writes are disabled (cron) or the record has no usable id. published_in (work → venue) is minted
    ONLY when a venue is known; enrich's Crossref/Unpaywall/arXiv records carry no OpenAlex venue id,
    so that arm is inert today (declared, forward-looking). Does NOT store a doc<->work same_as: that
    is derived at query time from external_ids; storing it would double-book. Idempotent upsert, so a
    re-enrich (or a cache-hit re-tap) is an honest last_seen bump, never a duplicate row."""
    try:
        nid = _work_node_id(rec)
        if not nid:
            return
        from omniseek.core.recall import writer
        integ = rec.get("integrity") or {}
        attrs: dict = {}
        if integ.get("retracted") is not None:
            attrs["retracted"] = integ.get("retracted")
        if rec.get("is_oa") is not None:
            attrs["is_oa"] = rec.get("is_oa")
        if rec.get("pdf_url"):
            attrs["pdf_url"] = rec.get("pdf_url")   # Phase 2b: the OA full-text handle, placed by id once warmed
        if rec.get("doi"):
            attrs["doi"] = rec.get("doi")
        if rec.get("citation_count") is not None:
            attrs["citation_count"] = rec.get("citation_count")
        node = {"id": nid, "kind": "work", "label": None, "attrs": attrs or None}
        edges: list[dict] = []
        # published_in: only when a venue id is actually known (none in enrich's current records → no
        # edge minted). Kept as the tap's declared, forward-looking vocabulary; never mint a venue
        # node without an id-namespaced source (the design has only venue:openalex:…).
        venue = rec.get("venue")
        if isinstance(venue, dict) and venue.get("id"):
            venue_nid = f"venue:openalex:{venue['id']}"
            edges.append({"src": nid, "dst": venue_nid, "type": "published_in",
                          "tier": "M", "method": "api:openalex"})
            writer.enqueue_graph([node, {"id": venue_nid, "kind": "venue",
                                         "label": venue.get("display_name") or None, "attrs": None}],
                                 edges)
        else:
            writer.enqueue_graph([node], edges)
    except Exception as exc:  # noqa: BLE001 — a tap failure must NEVER break enrich
        logger.debug("enrich graph tap swallowed: %s", exc)


async def _acounts(axs: list[str]) -> dict[str, int]:
    """Citation counts of arXiv papers from ONE S2 batch call (through _s2's breaker and rate gate). An id S2
    does not know, or every id when S2 did not answer, is absent: its count is "not fetched"."""
    from omniseek.core import _s2
    out: dict[str, int] = {}
    for p in await _s2.aget_papers(axs, fields=["externalIds", "citationCount"]) or []:
        ax = (getattr(p, "externalIds", None) or {}).get("ArXiv")
        if ax and getattr(p, "citationCount", None) is not None:
            out[str(ax)] = p.citationCount
    return out


async def aenrich(ids: list[str]) -> list[dict]:
    """For each DOI / arXiv id: open-access PDF + integrity + citation count. Keyless.

    Cache keys on the CANONICAL paper identity (_canonical_key), NOT the raw string, so every
    reference form of one paper shares one row (no per-form divergence, no duplicate upstream calls).
    A COMPLETE record caches _TTL_OK (24h); a DEGRADED record (a needed backend was unreachable, so a
    None is "not fetched") caches _TTL_DEGRADED so a transient failure self-heals instead of persisting
    a false null for a day (the 2026-07-10 citation-count bug: a transient S2 None cached 24h).
    The lookups are awaited on the loop; the cache read and write go to the IO lane.

    All papers of a call are looked up together: one S2 batch and one arXiv lookup for every arXiv id, the
    DOIs side by side under their hosts' gates. One after another (S2's 1 s slot and retries, then arXiv's 3 s
    crawl delay, per paper) a list of eight ran past the entry's 180 s and came back with nothing
    (2026-12-01: 7 of 21 calls failed, the median took 52 s)."""
    raws = list(ids or [])
    keys = [_canonical_key(r) for r in raws]
    recs: dict[str, dict] = {}        # canonical key -> record
    fresh: dict[str, bool] = {}       # the ones looked up in this call -> degraded
    todo: list[str] = []

    async def from_cache(key: str) -> None:
        ok, cached = await portal.run_io(cache.get, cache.make_key("enrich", key))  # past its budget: a miss
        if ok and cached is not None:
            recs[key] = cached
        else:
            todo.append(key)

    asked = list(dict.fromkeys(keys))[:_MAX_IDS]
    async with anyio.create_task_group() as tg:
        for key in asked:
            tg.start_soon(from_cache, key)

    async def arxiv_papers(axs: list[str]) -> None:
        got: dict = {}

        async def counts() -> None:
            got["counts"] = await _acounts(axs)

        async def integrity() -> None:
            got["integrity"] = await _aarxiv_integrity(axs)

        async with anyio.create_task_group() as tg:
            tg.start_soon(counts)
            tg.start_soon(integrity)
        for ax in axs:
            integ = got["integrity"][ax]
            recs[f"arxiv:{ax}"] = {
                "id": ax, "kind": "arxiv", "doi": f"10.48550/arXiv.{ax}",
                # .pdf suffix so omniseek_read_document/_fmt_of routes it to the PDF reader (a bare
                # /pdf/<id> has no extension → was rejected as "unsupported"). arXiv serves both.
                "is_oa": True, "pdf_url": f"https://arxiv.org/pdf/{ax}.pdf",
                "oa_url": f"https://arxiv.org/abs/{ax}", "oa_status": "green", "oa_by": "arxiv",
                "citation_count": got["counts"].get(ax),
                "integrity": integ}
            # DEGRADED iff a backend we NEEDED could not answer: S2 returned no record (the count is "not
            # fetched", not a real absent 0), or the arXiv Atom integrity check could not run ("not
            # checked"). retracted=None is NORMAL for an arXiv-only paper (no journal DOI), so it is NOT a
            # degrade signal here; the note carries the honest checked/not-checked fact.
            fresh[f"arxiv:{ax}"] = ax not in got["counts"] or "not checked" in (integ.get("note") or "")

    async def doi_paper(key: str, raw: str) -> None:
        doi, got = _doi(raw), {}

        async def integrity() -> None:
            got["integrity"] = await _aintegrity(doi)

        async def oa() -> None:
            got["oa"] = await _aunpaywall(doi)

        async with anyio.create_task_group() as tg:
            tg.start_soon(integrity)
            tg.start_soon(oa)
        # Surface the count Crossref returned inside _aintegrity at the record top level.
        recs[key] = {"id": raw, "kind": "doi", "doi": doi, **got["oa"],
                     "citation_count": got["integrity"].get("citation_count"), "integrity": got["integrity"]}
        # DEGRADED iff a backend was unreachable: a LIVE Crossref message ALWAYS yields
        # retracted as a bool, so retracted=None means the Crossref call errored; is_oa=None
        # means the Unpaywall call errored. Either -> cache briefly so it self-heals.
        fresh[key] = got["integrity"].get("retracted") is None or got["oa"].get("is_oa") is None

    first = {}
    for key, r in zip(keys, raws):
        first.setdefault(key, r)
    axs = [k.split(":", 1)[1] for k in todo if k.startswith("arxiv:")]
    async with anyio.create_task_group() as tg:
        if axs:
            tg.start_soon(arxiv_papers, axs)
        for key in todo:
            if key.startswith("doi:"):
                tg.start_soon(doi_paper, key, first[key])
            elif not key.startswith("arxiv:"):
                recs[key] = {"id": first[key], "error": "not a DOI or arXiv id"}
                fresh[key] = False  # a malformed id is a stable, deterministic fact — cache normally
    for key, degraded in fresh.items():
        await portal.run_io(  # past its budget the write lands on its own
            functools.partial(cache.set, cache.make_key("enrich", key), recs[key],
                              ttl=_TTL_DEGRADED if degraded else _TTL_OK))
    out: list[dict] = []
    for key, r in zip(keys, raws):
        rec = recs.get(key)
        rec = {**rec, "id": r} if rec is not None else {   # share the resolved facts; echo the caller's own id form
            "id": r, "error": f"not asked: at most {_MAX_IDS} papers a call, ask for the rest in another one"}
        out.append(rec)
        _graph_tap(rec)          # mint the work node's integrity/OA facts (fail-open, enqueue-only)
    return out
