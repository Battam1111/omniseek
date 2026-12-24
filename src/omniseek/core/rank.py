"""Cross-source dedup + unified ranking.

``search_many`` returns one bucket per source, so the same paper shows up 4×
(arxiv + openalex + semantic_scholar + crossref), and there is no order across
sources. This module collapses duplicates and ranks the survivors by a
TRANSPARENT blend of keyword relevance, recency, and engagement — turning N raw
per-source streams into one "here's what actually matters" list.

Dedup fingerprint (first that applies), chosen so the SAME item from different
sources lands on the SAME key:
  1. explicit DOI in metadata
  2. normalized title, if substantial (≥20 alnum chars) — the universal
     cross-source key for papers/articles (arxiv & openalex share a title, not a URL)
  3. arXiv id / DOI parsed from the URL
  4. normalized URL
  5. source:source_id (last resort — never merges across sources)

Ranking is intentionally simple + explainable (no opaque learned weights):
  query present →  relevance · (0.60 + 0.25·recency + 0.15·heat)
  query absent  →  0.70·recency + 0.30·heat      (browse/digest mode)
then a light cross-source corroboration nudge (×up to ~1.15 when several sources
independently surface the same work) — a SIGNAL, not truth; the agent re-judges.
The chosen item's score is stamped into ``metadata._rank``; the corroborating
sources into ``metadata.also_in`` + their count into ``metadata.corroboration`` —
so the ranking is auditable, never a black box.

Recency and heat MULTIPLY the relevance (2026-12-25); until then the same three weights were summed.
Two faults of the sum: a document off the topic but new and popular earned up to 0.40 on its own and
stood above an old one on the topic; and since relevance is a share of the batch's best, how much
recency weighed depended on how strong that one best document happened to be. In a product a document
without relevance gets nothing, and dividing every relevance by the same best changes no order.
Search engines combine the two this way by default (Elasticsearch function_score: boost_mode
"multiply"). Measured on 60 recorded searches of the live sources, the top tens graded without knowing
which way chose them: documents on the topic among the first ten 0.717 before, 0.767 after (95% of the
difference: 0.020 to 0.083), nDCG@10 0.751 and 0.803. The last 28 searches were recorded after the
choice was made and agree with it. With PASSAGE_TOKENS and the two changes to the local index's part
(recall.embed.ALIKE, the prior's fixed scale), the same 60 searches run end to end, index included:
0.680 before, 0.793 after (0.072 to 0.158), nDCG@10 0.650 and 0.760; the Chinese ones 0.597 and 0.756.

The three terms (2026-10-20; measured on the recording):
  relevance  BM25 (relevance.doc_scores, title 3x body) divided by the batch's best. A source with no
             body sends "" (never a placeholder text). An empty body is scored as UNKNOWN length (the
             average body length of the batch), not as zero length, which made a bare title the
             strongest match (``empty_body_unknown``). Its words are still absent: only the title
             can match. (Sorting empty bodies after all others measured worse on the paper queries.)
             The query's adjacent word pairs are extra BM25 terms at ``PHRASE_WEIGHT``: words of the query that stand apart in a document ("Point-Based Distributed
             Zeroth-Order" for "distributed point function") count less than the query's phrase.
             For a query that holds Chinese, Japanese or Korean, the score is multiplied by the share
             of the query that one passage of the document holds (``PASSAGE_TOKENS``).
             The vector-recall prior (``recall_rrf``, perception-memory docs only; the vector half
             brings only what is at least recall.embed.ALIKE like the query) may stand in for
             relevance when it is higher; for a document that matches lexically only above what one
             stored copy can earn (``_prior_counts``), since below that it is only a rank inside the
             index, whose first hit would otherwise score like the batch's best literal match.
  recency    1.0 today, 0.5 at ~30 days (``_recency``). An undated document gets the batch's median.
  heat       a FIXED transform of the document's own attention signals (``_heat``):
             min(1, log1p(value) / log1p(cap of that signal name)), the best over its signals. The
             caps (``HEAT_CAPS``) are read off a recording, not the batch, so a document's heat never
             depends on what else came back. A document with no signal whose scale is known has an
             UNKNOWN heat, not a zero one: it gets the batch's median heat (the median of the
             documents that have one). Zero is kept for a real zero (a paper with 0 citations).
"The batch" for the statistics above (BM25's document count, term frequencies and average length,
the best relevance, the two medians) is the documents of the sources that returned at least one
document holding a query word. A source that answered nothing on the topic therefore moves nobody
else's rank (counting it changed the order in 26 of 45 recorded queries).
Browse mode (no query words) uses every document.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone
from typing import Callable, Optional

from omniseek.core import relevance
from omniseek.core.normalize import Document, to_utc

logger = logging.getLogger(__name__)

from omniseek.core.recall import graph as _graph  # noqa: E402 — the graph write verb + mint registry
from omniseek.core.recall import RRF_C as _RRF_C  # noqa: E402 (the recall fusion's smoothing constant)

# Vocabulary this tap MINTS (vocabulary-by-minting, design section 3): declared on the tap itself,
# registered at import, folded into ``_graph.declared_vocabulary`` as the computed union; ACTUAL
# graph data must stay within that union. The conflicts tap is the event layer's second
# half: it mints ``conflicts`` A-tier edges (doc <-> doc) where dedup already found same-work signal
# DIVERGENCE across sources. NO node kinds (doc endpoints are virtual/thin), NO new methods beyond
# ``signal:divergence``. The edge attrs carry the signal NAME and its KIND (e.g. "engagement"), so
# views/agents can mechanically filter the cross-platform engagement-count noise class the GRPO
# dogfood exposed. THE DETECTION lives in ``dedup`` (the only place a group's collapsed members are
# still visible); the HOOK is fail-open on the ranked-search path (fetcher.py).
GRAPH_MINTS = {
    "kinds": [],
    "edge_types": ["conflicts"],
    "methods": ["signal:divergence"],
}
_graph.register_mints("conflicts", kinds=GRAPH_MINTS["kinds"],
                      edge_types=GRAPH_MINTS["edge_types"], methods=GRAPH_MINTS["methods"])

_ARXIV_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})", re.I)
_DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:a-z0-9]+", re.I)
_TITLE_MIN = 20  # min normalized-title length to use it as a merge key


def _norm_title(t: str) -> str:
    # keep EVERY Unicode letter + digit, drop the rest; lowercase. Superset of relevance.tokenize's
    # letter coverage (anti-drift: no script the tokenizer can see may be fingerprint-blind). The old
    # class kept only ascii+CJK, so a Korean / Cyrillic title normalized to "" and could never act
    # as a merge key (guarded from wrong-merging only by _TITLE_MIN).
    return re.sub(r"[\W_]+", "", (t or "").lower())


def _norm_url(u: str) -> str:
    u = (u or "").split("?")[0].split("#")[0].rstrip("/").lower()
    return re.sub(r"^https?://(www\.)?", "", u)


def _norm_doi(s: str) -> str:
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", str(s).lower().strip())


def _divergence_ratio(v1: float, v2: float):
    """The same-work divergence ratio for two numeric signal values: ``max/min`` of their
    MAGNITUDES, or the string ``"inf"`` for the two unbounded classes (one side 0 and the other
    not; opposite SIGNS, where no finite magnitude ratio is meaningful and the disagreement is
    categorical, e.g. a downvoted vs upvoted score). Returns ``None`` when the two values are
    EQUAL (equal is not a divergence, so it never ranks). Signals CAN be negative (a reddit
    score, a net loss), so the ratio is defined over |v|; a bare signed max/min would mis-rank
    a real 5x divergence like -10 vs -2 as 0.2 and a sign flip as negative. Pure. The phase 7
    detector RANKS by this ratio and does not gate on it (rank, never a score gate)."""
    if v1 == v2:
        return None            # equal values are not a divergence
    if v1 * v2 < 0:
        return "inf"           # opposite signs: categorical disagreement (ranks first)
    hi, lo = max(abs(v1), abs(v2)), min(abs(v1), abs(v2))
    if lo == 0:
        return "inf"           # one side 0, the other nonzero -> unbounded ratio (ranks first)
    return hi / lo


def _round_sig(x: float, sig: int = 3):
    """Round ``x`` to ``sig`` significant figures (the stamp's ratio precision). ``"inf"`` and any
    non-finite/non-numeric value passes through unchanged (the divergence ratio serializes "inf" as a
    string). Pure."""
    if not isinstance(x, (int, float)) or x == 0 or not math.isfinite(x):
        return x
    from math import floor, log10
    return round(x, -int(floor(log10(abs(x)))) + (sig - 1))


def fingerprint(doc: Document) -> str:
    """A key that lands the SAME item on the SAME string across sources.

    TITLE FIRST (≥20 alnum chars): it's the only field all paper/article sources
    expose consistently — arxiv keys a paper by its URL/id, openalex by a DOI-URL,
    semantic_scholar by its own id, but they ALL carry the same title. Identifier
    keys (DOI/arxiv-id) are unreliable for cross-source merge because each source
    exposes a *different* identifier for the same work, so they're used only as a
    fallback for short/empty titles. (Caveat: two distinct items sharing a long
    title — e.g. an identically-named job at two companies — will merge; the
    survivor's ``also_in`` makes that visible/auditable.)
    """
    nt = _norm_title(doc.title)
    if len(nt) >= _TITLE_MIN:
        return f"title:{nt}"
    doi = (doc.metadata or {}).get("doi")
    if doi:
        return f"doi:{_norm_doi(doi)}"
    m = _ARXIV_RE.search(doc.url or "")
    if m:
        return f"arxiv:{m.group(1)}"
    m = _DOI_RE.search(doc.url or "")
    if m:
        return f"doi:{_norm_doi(m.group(0))}"
    nu = _norm_url(doc.url)
    if nu:
        return f"url:{nu}"
    return f"id:{doc.source}:{doc.source_id}"


def _strong_ids(doc: Document) -> set:
    """The STRONG work ids (DOI / arXiv only) a doc exposes, for id-reconciliation. A DOI or arXiv id is
    a UNIQUE work identity, so two docs sharing one ARE the same work even when their long titles differ
    (a bilingual CN/EN rename, a preprint-vs-published retitle) -- exactly the case title-first
    fingerprinting structurally misses. Restricted to doi/arxiv (never a generic external_ids key). Pure."""
    ids: set = set()
    meta = doc.metadata or {}
    ext = meta.get("external_ids")
    ext = ext if isinstance(ext, dict) else {}
    for _d in (meta.get("doi"), ext.get("doi")):
        if _d:
            ids.add("doi:" + _norm_doi(_d))
    if ext.get("arxiv"):
        ids.add("arxiv:" + str(ext["arxiv"]).strip())
    m = _ARXIV_RE.search(doc.url or "")
    if m:
        ids.add("arxiv:" + m.group(1))
    m = _DOI_RE.search(doc.url or "")
    if m:
        ids.add("doi:" + _norm_doi(m.group(0)))
    return ids


def _pick_best(group: list[Document]) -> Document:
    """Richest representative of a duplicate group: most content, then score."""
    return max(group, key=lambda d: (len(d.content or ""), d.attention_value() or 0))


def _enrich_handle(doc: Document):
    """The id omniseek_paper_enrich needs (OA PDF / retraction / citation count), in ANY form it may be
    carried. S2 buries doi + arxiv under metadata.external_ids and fetcher._place_scholarly_fields
    flattens them AFTER ranking, so a check that looks only at metadata.doi reports a handle missing
    when it is merely not yet flattened (that false reading measured 25% of groups 'losing' a handle;
    the true figure, counting every form, is 2%). Returns None only when the doc really has none."""
    m = doc.metadata or {}
    ext = m.get("external_ids")
    ext = ext if isinstance(ext, dict) else {}
    return (m.get("doi") or m.get("arxiv_id") or m.get("paper_id")
            or ext.get("DOI") or ext.get("ArXiv") or None)


def dedup(docs: list[Document],
          backend_of: Optional[Callable[[str], str]] = None) -> list[Document]:
    """Collapse cross-source duplicates; annotate survivors with ``also_in``.

    ``backend_of`` (injected by the caller to avoid a rank->fetcher import cycle) maps a source name
    to its upstream BACKEND, so ``corroboration`` counts DISTINCT backends rather than source names —
    the OpenAlex family (openalex + openalex_cn + org_watch slices) is ONE independent voice, not
    four. Absent → the historical source-name count (byte-identical for callers that do not inject it)."""
    groups: dict[str, list[Document]] = {}
    order: list[str] = []
    for d in docs:
        fp = fingerprint(d)
        if fp not in groups:
            groups[fp] = []
            order.append(fp)
        groups[fp].append(d)

    # ID-RECONCILIATION (litstudy DocumentIdentifier.matches): TITLE-first fingerprinting never reaches
    # the DOI/arXiv id for a long title, so two docs with the SAME exact DOI but DIFFERENT long titles (a
    # bilingual CN/EN rename, a preprint-vs-published retitle) land on distinct 'title:' keys and never
    # merge. Union any fingerprint GROUPS that share a strong id. ADDITIVE: it can only MERGE, never split
    # (title-first is preserved), and an exact-id merge is SAFER than a title merge (a DOI is a unique work
    # id; it cannot false-merge two distinct same-titled items the way a shared long title can).
    _fp_ids = {fp: set().union(*(_strong_ids(d) for d in grp)) for fp, grp in groups.items()}
    _parent = {fp: fp for fp in order}

    def _find(x: str) -> str:
        while _parent[x] != x:
            _parent[x] = _parent[_parent[x]]
            x = _parent[x]
        return x

    _seen_id: dict[str, str] = {}
    for fp in order:
        for _sid in _fp_ids[fp]:
            if _sid in _seen_id:
                _a, _b = _find(_seen_id[_sid]), _find(fp)
                if _a != _b:
                    _parent[_b] = _a
            else:
                _seen_id[_sid] = fp
    id_union_fps: set = set()
    if any(_find(fp) != fp for fp in order):  # at least one id-union happened -> rebuild groups
        _rep_members: dict[str, list[Document]] = {}
        _merged_order: list[str] = []
        _rep_count: dict[str, int] = {}
        for fp in order:  # first-seen order preserved; the union anchor is the earliest fp in each union
            root = _find(fp)
            _rep_count[root] = _rep_count.get(root, 0) + 1
            if root not in _rep_members:
                _rep_members[root] = []
                _merged_order.append(root)
            _rep_members[root].extend(groups[fp])
        id_union_fps = {root for root, c in _rep_count.items() if c > 1}  # reps that absorbed >1 fp
        groups, order = _rep_members, _merged_order

    out: list[Document] = []
    for fp in order:
        grp = groups[fp]
        best = _pick_best(grp)
        add: dict = {}
        if len(grp) > 1:
            srcs = {d.source for d in grp}
            others = sorted(srcs - {best.source})
            if others:
                add["also_in"] = others  # provenance stays SOURCE names (the agent reads these)
            # Corroboration = distinct independent BACKENDS, not source names: the OpenAlex family
            # (openalex + openalex_cn + org_watch slices) shares one corpus + budget + breaker, so a
            # work surfaced by 4 of its slices is ONE independent voice, not four — counting names
            # inflates the independence signal the agent triangulates on. Absent backend_of → the
            # historical source-name count.
            backends = {backend_of(d.source) for d in grp} if backend_of else srcs
            if len(backends) > 1:
                add["corroboration"] = len(backends)
            # ① carry the RICHEST scholarly IDENTITY across the merge: if the survivor is NOT
            #    the OpenAlex member but a collapsed OpenAlex duplicate carries structured authorships (exact
            #    person ids + institutions), preserve them so the placement lift
            #    (fetcher._place_scholarly_fields) surfaces the identity layer on the survivor -- else an S2 /
            #    other-source survivor loses the OpenAlex identity at dedup (its doi often differs from
            #    OpenAlex's, so the collapse is TITLE-based). Safe on a title merge HERE: only an OpenAlex doc
            #    carries raw.authorships, so this is always a SCHOLARLY merge on a LONG paper title (distinct
            #    papers do not share a long title -- unlike short generic JOB titles), AND the merge already
            #    treats the group as ONE work (also_in / corroboration / citation-conflict); the carry only
            #    rides that existing same-work judgment, adding no new merge risk.
            _best_raw = (best.metadata or {}).get("raw")
            if not (isinstance(_best_raw, dict) and _best_raw.get("authorships")):
                for _m in grp:
                    if _m is best:
                        continue
                    _mm = _m.metadata or {}
                    _mraw = _mm.get("raw")
                    if isinstance(_mraw, dict) and isinstance(_mraw.get("authorships"), list) and _mraw["authorships"]:
                        add["_merged_authorships"] = _mraw["authorships"]
                        if not (best.metadata or {}).get("openalex_id") and _mm.get("openalex_id"):
                            add["openalex_id"] = _mm.get("openalex_id")
                        break
            # --- #11 signal_conflicts: same-named NUMERIC Signal values that DIVERGE across the
            #     group's different-source members. Detected HERE because the merge is the only
            #     place the collapsed members are still visible (post-dedup one survivor per group
            #     remains, so any later cross-doc comparison compares DIFFERENT works — the
            #     2026-07-01 dogfood noise). Mechanical flag; never fed to ranking (the razor);
            #     fail-open.
            #     No ratio GATE: "how much divergence is worth flagging" is a judgment-shaped
            #     constant; the detector MEASURES every same-work numeric divergence (its max/min ratio), RANKS by that
            #     ratio DESC, and keeps the top-3 per doc — a RESOURCE cap, not an epistemic line
            #     (the RRF discipline: rank, never a score gate). Equal values are not a divergence
            #     (skipped); a zero-vs-nonzero pair is an unbounded "inf" ratio and ranks first.
            #     Materiality is the reader's judgment; the stamp carries the number.
            try:
                # Collect ALL cross-source same-name numeric divergences first, each with its
                # measured ratio, THEN rank by ratio DESC and cap — so the survivors are "the most
                # divergent, with numbers", never "whichever the iteration order reached before a
                # cap". Each candidate carries both the agent-visible stamp fields AND the private
                # tap record (full identities + the signal's KIND + the raw values), built in one
                # pass so the two never drift; the fetcher POPS the private _conflict_pairs key
                # before returning (the STABILITY contract: signal_conflicts is additive-only).
                _cands: list[tuple] = []   # (rank_key, seq, conf_entry, pair_record)
                _seq = 0
                for _i, _da in enumerate(grp):
                    for _db in grp[_i + 1:]:
                        if _da.source == _db.source:
                            continue
                        # sorted() over the shared signal names so equal-ratio ties (same ratio,
                        # different signal) fall back to a DETERMINISTIC ``_seq`` (set order is not).
                        for _nm in sorted(set(_da.signals or {}) & set(_db.signals or {})):
                            _v1, _v2 = _da.signals[_nm].value, _db.signals[_nm].value
                            if _v1 is None or _v2 is None:
                                continue
                            _ratio = _divergence_ratio(_v1, _v2)
                            if _ratio is None:      # equal values are not a divergence
                                continue
                            _r_stamp = "inf" if _ratio == "inf" else _round_sig(_ratio, 3)
                            # rank key: "inf" sorts above every finite ratio (unbounded divergence).
                            _rank_key = math.inf if _ratio == "inf" else _ratio
                            _cands.append((_rank_key, _seq, {
                                "topic": _nm,
                                "source_a": _da.source,
                                "claim_a": f"{_nm}={_v1} ({_da.signals[_nm].unit or ''})",
                                "source_b": _db.source,
                                "claim_b": f"{_nm}={_v2} ({_db.signals[_nm].unit or ''})",
                                "ratio": _r_stamp,
                            }, {
                                "a": (_da.source, _da.source_id),
                                "b": (_db.source, _db.source_id),
                                "signal": _nm,
                                "kind": getattr(_da.signals[_nm], "kind", None),
                                "values": {_da.source: _v1, _db.source: _v2},
                                "ratio": _r_stamp,
                            }))
                            _seq += 1
                # rank by ratio DESC; ``_seq`` (insertion order) is a stable, deterministic
                # tie-break so equal-ratio divergences keep a fixed order across runs.
                _cands.sort(key=lambda c: (-c[0], c[1]))
                _top = _cands[:3]              # the per-doc RESOURCE cap (unchanged), applied by RANK
                if _top:
                    add["signal_conflicts"] = [c[2] for c in _top]
                    add["_conflict_pairs"] = [c[3] for c in _top]   # PRIVATE: fetcher pops it
            except Exception:  # noqa: BLE001 — one signal's failure never corrupts the merge
                pass
        # Curator phase 2 attribution stamps (pure facts, no judgment; stamped on EVERY survivor,
        # singletons included, so the yield tap can TRUST field presence rather than infer absence).
        # live_sources: group members that were LIVE this run (a recall-index rehydration carries
        #   metadata.from_index=True and is NOT live: the live feed went quiet, recall carries it).
        # merge_basis: did this group collapse on a STRONG id (doi/arxiv/url) or only a shared long
        #   TITLE? A title-only merge across sources is WEAK corroboration (two distinct same-titled
        #   jobs merge; see fingerprint caveat) and must NOT strip a sole-contributor credit.
        live_srcs = sorted({d.source for d in grp if not (d.metadata or {}).get("from_index")})
        add["live_sources"] = live_srcs
        add["merge_basis"] = "id" if (fp in id_union_fps or not fp.startswith("title:")) else "title"
        # Preserve the recall RRF prior + via across the collapsed group: _pick_best may keep a
        # member WITHOUT the stamp (a richer LIVE doc collapsing a vector-found index doc), and that
        # stamp is exactly what lifts a semantic-only hit in merge_rank. Take the MAX rrf; via=both
        # if both arms (or a prior 'both') are present.
        rrfs = [(d.metadata or {}).get("recall_rrf") for d in grp]
        rrfs = [r for r in rrfs if isinstance(r, (int, float))]
        if rrfs:
            vias = {(d.metadata or {}).get("recall_via") for d in grp}
            vias.discard(None)
            add["recall_rrf"] = max(rrfs)
            add["recall_via"] = "both" if (len(vias) > 1 or "both" in vias) else next(iter(vias), None)
        # Same reason the rrf stamp is preserved just above: _pick_best optimizes for CONTENT LENGTH,
        # so the richest-TEXT member can be the very one missing a field a sibling carried. Measured
        # 2026-07-25 over real broad-search corpora (46 duplicate groups): the survivor was UNDATED
        # while a sibling had a real date in 7% of groups, and carried no enrich handle at all in 2%.
        # Both are strict information LOSS, not a trade: OmniSeek held the fact one document over and
        # dropped it. Losing the date now costs twice, since merge_rank scores recency off doc.date,
        # so a paper published days ago gets ranked as median-aged. The group is the SAME WORK by
        # construction (that is what this merge already asserts when it carries authorships and mints
        # conflict edges), so adopting a sibling's value adds no merge risk that is not already taken.
        # Provenance is stamped rather than implied: a borrowed fact is never presented as native.
        if best.date is None:
            for _m in grp:
                if _m.date is not None:
                    best.date = _m.date
                    add["date_from"] = _m.source
                    break
        if _enrich_handle(best) is None:
            for _m in grp:
                _mh = _enrich_handle(_m)
                if _mh is not None:
                    _mmeta = _m.metadata or {}
                    for _k in ("doi", "arxiv_id"):
                        if _mmeta.get(_k) and not (best.metadata or {}).get(_k):
                            add[_k] = _mmeta[_k]
                    add["ids_from"] = _m.source
                    break
        if add:
            best.metadata = {**(best.metadata or {}), **add}
        out.append(best)
    return out


# ── graph write tap (design section 6 + phase 4 taps row): mint conflicts edges from dedup divergence ──
# THE MINT RULE (design "Mint the product"): the tap mints what dedup RETURNS as a divergence
# record, not its internal comparison material. Each record carries both members' full identities +
# the signal's name + KIND + the two raw values (collected in ``dedup`` under the private
# ``_conflict_pairs`` stamp the fetcher pops). The builder is PURE (records -> (nodes, edges)) so
# it runs with zero network; ``_conflict_tap`` wraps enqueue_graph fail-open (a
# tap failure must NEVER break the search the agent gets). NO nodes are minted — the doc endpoints
# are virtual/thin document rows, and a stored edge does not require a node row for its endpoints.

def _conflict_mints(records: list) -> tuple[list[dict], list[dict]]:
    """From dedup's conflict RECORDS (each ``{a: (source, source_id), b: (source, source_id),
    signal: str, kind: str|None, values: {...}, ratio: float|"inf"}``): one ``conflicts`` A-tier edge
    doc <-> doc per record, method ``signal:divergence``, attrs {signal, kind, values, ratio}. ``kind``
    is the SIGNAL's kind field (e.g. "engagement") lifted from the diverging signals, so views/agents
    can mechanically filter the engagement-count noise class; ``ratio`` is the measured max/min
    divergence (the edge carries the number, materiality is the reader's). No nodes (doc endpoints
    are virtual/thin). The writer normalizes the symmetric pair to src < dst, so do NOT pre-sort here.
    A record with a missing endpoint is skipped (fail-open). Pure."""
    edges: list[dict] = []
    for rec in (records or []):
        if not isinstance(rec, dict):
            continue
        a = rec.get("a") or ()
        b = rec.get("b") or ()
        if len(a) != 2 or len(b) != 2 or not a[0] or not a[1] or not b[0] or not b[1]:
            continue
        a_nid = _graph.doc_node_id(a[0], a[1])
        b_nid = _graph.doc_node_id(b[0], b[1])
        if a_nid == b_nid:
            continue
        edges.append({"src": a_nid, "dst": b_nid, "type": "conflicts", "tier": "A",
                      "method": "signal:divergence",
                      "attrs": {"signal": rec.get("signal"), "kind": rec.get("kind"),
                                "values": rec.get("values"), "ratio": rec.get("ratio")}})
    return [], edges


def _conflict_tap(records: list) -> None:
    """FAIL-OPEN wrapper (the relations.py idiom): build the conflicts edges from dedup's records and
    enqueue them through the single-writer queue. Never raises (a tap failure must NEVER break the
    search); NO-OP when writes are disabled (cron) or there are no records. Import the writer INSIDE
    the try so an import hiccup degrades to a swallow, never a broken search."""
    try:
        _nodes, edges = _conflict_mints(records)
        if not edges:
            return
        from omniseek.core.recall import writer
        writer.enqueue_graph([], edges)
    except Exception as exc:  # noqa: BLE001 — a tap failure must NEVER break the search
        logger.debug("conflicts graph tap swallowed: %s", exc)


def _recency(doc: Document, now: datetime, unknown: float = 0.3) -> float:
    """Age score: 1.0 today, 0.5 at ~30d. ``unknown`` is what an UNDATED doc scores.

    The 0.3 default is kept only for direct callers; merge_rank passes the candidate set's MEDIAN
    instead, because a FIXED floor turned out to reward missing metadata. Measured 2026-07-25 over
    real broad searches: 23% of the ranked corpus carries no date at all, and the sources concerned
    are entirely dateless (youtube 15/0, pmlr 10/0, transformer_circuits 10/0, ajo 5/0), while the
    DATED docs competing with them scored 0.04-0.29, i.e. essentially all BELOW the 0.3 floor. So
    "neutral-low" was neutral only against an imagined distribution; against the real one it was
    near the TOP, and an undated video outscored a genuinely 4-month-old paper on recency."""
    dt = to_utc(doc.date)
    if not dt:
        return unknown
    age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return 1.0 / (1.0 + age_days / 30.0)  # 1.0 today, 0.5 at ~30d


# Heat caps (2026-10-20). PROVISIONAL, calibrate 2026-10-27. Derivation: for every
# attention-class signal name (engagement / citation) seen at least 20 times in a broad-search
# recording plus two more recorded queries (27,156 + 873 recorded documents),
# the 95th percentile of its values. At or above its cap a signal counts
# as full attention (1.0); below it, log1p(value) / log1p(cap). Read at p99 instead, the replay gave
# the 23 paper queries 216 and the 20 control queries 121 on-topic in their top 10
# (p95: 215, 121), so the choice is not sharp; p95 was fixed before looking.
# A name not in this table is not on any known scale: it counts as no signal
# (unknown heat), never as a guess. Recalibrate by re-running derive_caps on a newer recording.
HEAT_CAPS: dict[str, float] = {
    "citations": 104.0, "comments": 128.0, "downloads": 336.0, "episode_count": 2000.0,
    "favourites": 3.0, "likes": 11.0, "points": 65.0, "posts": 32.0, "reblogs": 3.0,
    "replies": 112.0, "shares": 2.0, "stars": 812.0, "upvotes": 201.0, "views": 210987.0,
    "votes": 12.0,
}
_ATTENTION = ("engagement", "citation")

# Phrase pairs (2026-10-24). PROVISIONAL, calibrate with the next replay. The query's
# adjacent word pairs count as extra BM25 terms at this weight (relevance.doc_scores pair_weight):
# 0.10 / 0.85, the ordered-window over single-term weight of the sequential dependence model
# (Metzler & Croft, SIGIR 2005, the published default 0.85 / 0.10 / 0.05), fixed before the replay
# was read. Replay of the 45 recorded queries (with _prior_counts): weights
# 0.0588 / 0.1176 / 0.1765 / 0.25 gave the 23 paper queries 216 / 217 / 218 / 219 on-topic in their top
# 10 and the 20 control queries 125 / 126 / 126 / 125, so the choice is not sharp. Recalibrate by
# re-running the replay with other pair weights on a newer recording (pw:<x>).
PHRASE_WEIGHT = 0.10 / 0.85

# How much of a question stands together (2026-12-25; relevance.field_scores ``passage``), for queries
# that hold Chinese, Japanese or Korean. The fault it mends: "Rust 后端 实际体验" (Rust, backend, what it
# is like in practice) had a top ten with one page about Rust. How rare a word is gets counted among the
# candidates, and the sources had already chosen those by "Rust", so the word the question is about
# weighed least (0.7) and "际体", the slice across two other words, weighed most (3.8). Someone who writes
# "Rust 后端 实际体验" set three ideas apart by spaces, and a page that answers has them together, which
# a long page that holds each one somewhere does not show; so the score is multiplied by the share of
# the query that one passage holds. Documents are cut the way Dai and Callan cut them for ranking
# (SIGIR 2019: a passage every half passage, the title with each).
# PROVISIONAL 60 tokens, about two sentences of Chinese: on 18 recorded searches nDCG@10 was 0.748 at 60,
# 0.723 at 150 and 0.715 at 300; on all 34 Chinese searches, 16 of them recorded after 60 was chosen,
# 0.779 with it and 0.725 without (95% of the difference: 0.002 to 0.114). The same step on an English
# query made it worse (0.90 to 0.77): there every small word is set apart by spaces, "how" and "to" too.
PASSAGE_TOKENS = 60

# The text scoring's stand-in when it runs out of its budget (fetcher._RANK_BUDGET_S; in a burst of
# broad searches that is the wait for a slot of the process lane, 12-09 14:16: three searches in a row):
# the same scoring and blend (text_scores, _merge_finish) over each document's title and the first
# FALLBACK_BODY_CHARS characters of its body, on the event loop. Before, the documents came back in
# source order, and the first source of that order with an answer took the whole top: ai_incidents, a
# local index that answers at once with 8 incidents holding a common word ("report", "release"), took
# all 8 places for "Qwen3.5 technical report Gated DeltaNet hybrid" and "Qwen4-35B-A3B release".
# PROVISIONAL 500: the span _extract_hook reads the hook from (a lede or the head of an abstract).
# Its cost on the event loop was measured on the two recorded batches of that search.
FALLBACK_BODY_CHARS = 500


def _heat(doc: Document) -> Optional[float]:
    """The document's attention on a FIXED scale per signal name, 0..1, or None when it carries no
    attention signal whose scale is known (unknown, which merge_rank does not read as zero).

    WHY per signal name (measured 2026-07-25, kept): 10k views is unremarkable, 10k citations is
    legendary, so one curve over attention_value() put youtube at 0.47-0.98 and papers at 0.08-0.35.
    A percentile WITHIN each source's returned batch does not do: a batch-relative number is not a
    property of the document (the same paper scored differently depending on its neighbours), and the
    percentile gave a doc without any signal
    0.0, i.e. read "unknown" as "nobody looked at it" (an IACR ePrint paper with no counts at all fell
    behind every counted paper)."""
    best: Optional[float] = None
    for name, sig in (doc.signals or {}).items():
        if sig.kind not in _ATTENTION or not isinstance(sig.value, (int, float)):
            continue
        cap = HEAT_CAPS.get(name)
        if cap is None:
            continue
        x = min(1.0, math.log1p(max(0.0, float(sig.value))) / math.log1p(cap))
        best = x if best is None else max(best, x)
    return best


def _median(vals: list[float], default: float) -> float:
    vals = sorted(vals)
    return vals[len(vals) // 2] if vals else default


# The most RRF one stored copy can get (first in both recall arms): 2 / (c + 1). See _prior_counts.
_RRF_ONE_COPY = 2.0 / (_RRF_C + 1)


def _prior_counts(rel: float, rrf: float) -> bool:
    """Whether a document's vector-recall prior (``recall_rrf``) may stand in for its relevance.

    Always for a document with no lexical match (rel 0): lifting such hits is what the prior is for.
    For a document that matches lexically, only when the prior is above what ONE stored copy can get,
    i.e. the index holds several copies of the work ranked high (2026-10-24). Up to that
    bound the prior is only the document's rank among the index's own candidates: the index always has
    a first one, and divided by the batch's best prior it scored like the batch's best literal match.
    Measured on the replay: seven pytorch commit records holding
    "pytorch" only inside link URLs and "compile" once took 7 of the top 10 for "PyTorch compile
    error" this way, over forum threads holding all three words in their titles."""
    return rel <= 0.0 or rrf > _RRF_ONE_COPY + 1e-12


def _extract_hook(doc: Document, terms: list[str], cap: int = 120) -> str:
    """Extractive one-liner: the sentence from the doc's own text with the highest
    query-term overlap. Pure substring selection, NOT generative (OmniSeek does not
    editorialize) — the agent reads the hook to decide relevance at a glance."""
    if not terms:
        return ''
    text = (doc.title or '') + '. ' + (doc.content or '')[:500]
    # Split into sentences (period+space, newline, Chinese period)
    sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+|\n|。', text) if s.strip()]
    if not sents:
        return ''
    from omniseek.core.relevance import tokenize  # local import: keep the helper self-contained
    term_set = set(terms)
    best, best_n = '', 0
    for s in sents:
        n = len(term_set & set(tokenize(s)))
        if n > best_n:
            best, best_n = s, n
    if best_n == 0:
        return ''
    return best[:cap]


def text_scores(texts: list[tuple[str, str, str]], survivors: list[int],
                query: str) -> tuple[list[bool], list[float]]:
    """The text half of merge_rank: which survivors the batch statistics are taken over, and their
    lexical relevance. ``texts`` is (source, title or "", content or "") of every document BEFORE
    dedup, in order; ``survivors`` the indices into it of what dedup kept, in its order. Returns
    ``(inset, rels)`` aligned with ``survivors``: ``inset`` says which survivors the batch statistics
    are taken over (those of a source that returned at least one document holding a query word; every
    one in browse mode).

    Lexical relevance comes from the shared engine (omniseek.core.relevance: BM25-shaped,
    CJK-bigram-aware) so ranking and adapter-side filtering can never drift apart. Each title and
    content is tokenized ONCE and its tokens serve the topic check, the body length and the BM25 terms
    (the three of them tokenized every content again: about 3.8 passes over some 6.5 M characters of a
    broad search, 0.6 to 0.75 s, measured). Plain data in and out and module-level, because
    asearch_ranked runs it in the process lane (portal.run_cpu): on the
    event loop it held the loop for those 0.6 s, and for 0.14 to 0.35 s on a
    single-source search whose recalled index documents are long."""
    terms = relevance.query_terms(query)
    if not terms:
        # browse mode: every survivor counts and no document has a lexical score (doc_scores of a
        # term-less query is all zeros), so nothing needs tokenizing
        return [True] * len(survivors), [0.0] * len(survivors)
    toks = [(relevance.tokenize(t), relevance.tokenize(c)) for _s, t, c in texts]
    # The sources that answered on the topic (read before dedup, so a source whose only matching
    # document merged into another source's survivor still counts). See the module docstring. The
    # tokens of title + " " + content are the title's then the content's: the space ends every token.
    tset = set(terms)
    hit_sources = {texts[i][0] for i, (tt, tc) in enumerate(toks) if tset & (set(tt) | set(tc))}
    inset = [texts[i][0] in hit_sources for i in survivors]
    sub_rels = iter(relevance.doc_scores_tokens([toks[i] for i, k in zip(survivors, inset) if k], query,
                                                empty_body_unknown=True, pair_weight=PHRASE_WEIGHT,
                                                passage=PASSAGE_TOKENS if relevance.has_continua(query) else 0))
    return inset, [next(sub_rels) if k else 0.0 for k in inset]


def _merge_prep(results, backend_of):
    """Flatten, then dedup; returns (survivors, texts, survivor indices) for text_scores."""
    if isinstance(results, dict):
        docs: list[Document] = []
        for lst in results.values():
            docs.extend(lst)
    else:
        docs = list(results)
    # dedup keeps one of each group's own documents (it changes their date and metadata, never their
    # source, title or content), so the texts read here are the survivors' texts too
    texts = [(d.source, d.title or "", d.content or "") for d in docs]
    pos = {id(d): i for i, d in enumerate(docs)}
    kept = dedup(docs, backend_of=backend_of)
    return kept, texts, [pos[id(d)] for d in kept]


class RankTimeout(Exception):
    """``amerge_rank``'s text scoring did not finish within its ``timeout``. ``docs`` holds the first
    ``limit`` deduplicated documents ranked by the stand-in scoring over their titles and the heads of
    their bodies (FALLBACK_BODY_CHARS), stamped as merge_rank stamps them."""

    def __init__(self, docs: list) -> None:
        super().__init__("text scoring did not finish within its budget")
        self.docs = docs


async def amerge_rank(results, query: str, limit: int = 15,
                      backend_of: Optional[Callable[[str], str]] = None,
                      timeout: Optional[float] = None) -> list[Document]:
    """Flatten → dedup → rank (the ranking step OmniSeek calls merge_rank), for a caller ON the event
    loop (fetcher.asearch_ranked). ``results`` is a search_many dict or a flat list. ``backend_of`` is
    passed through to ``dedup`` so corroboration counts distinct BACKENDS (injected by the caller to
    avoid a rank->fetcher import cycle; absent → the historical source-name count). text_scores runs
    in a worker process of the process lane (portal.run_cpu). Only the texts cross (pickled on the
    loop: about 6.5 MB for a broad search). A worker that dies raises anyio.BrokenWorkerProcess here;
    nothing falls back to the loop.

    ``timeout`` (seconds, the wait for a slot of the lane included): past it the scoring is cancelled,
    which ends its worker process (anyio's to_process with cancellable=True kills it and drops it from
    the pool, so a stuck worker is replaced by a fresh one on the next call), and RankTimeout carries
    the documents ranked by the stand-in scoring over titles and body heads (FALLBACK_BODY_CHARS), done
    here on the loop. None waits as long as it takes."""
    import anyio
    from omniseek.core import portal
    docs, texts, survivors = _merge_prep(results, backend_of)
    with anyio.move_on_after(timeout) as scope:
        inset, rels = await portal.run_cpu(text_scores, texts, survivors, query or "",
                                           cancellable=timeout is not None)
    if scope.cancelled_caught:
        inset, rels = text_scores([(s, t, c[:FALLBACK_BODY_CHARS]) for s, t, c in texts], survivors, query or "")
        raise RankTimeout(_merge_finish(docs, inset, rels, query, limit))
    return _merge_finish(docs, inset, rels, query, limit)


def _merge_finish(docs: list[Document], inset: list[bool], rels: list[float], query: str,
                  limit: int) -> list[Document]:
    """The blend of merge_rank over the survivors and their text_scores; stamps the top ``limit``."""
    terms = relevance.query_terms(query or "")
    now = datetime.now(timezone.utc)
    # The undated doc's recency and the unsignalled doc's heat are UNKNOWN: each gets the median of the
    # documents that have one (a fixed floor or a zero both rewarded or punished missing metadata, see
    # _recency / _heat).
    _unknown_rec = _median([_recency(d, now) for d, k in zip(docs, inset) if k and d.date], 0.3)
    heats = [_heat(d) for d in docs]
    _unknown_heat = _median([h for h, k in zip(heats, inset) if k and h is not None], 0.0)
    scored = [[d, rel, _recency(d, now, unknown=_unknown_rec), (_unknown_heat if h is None else h),
               int((d.metadata or {}).get("corroboration", 1)),
               float((d.metadata or {}).get("recall_rrf") or 0.0)]
              for d, rel, h in zip(docs, rels, heats)]
    max_rel = max((s[1] for s in scored), default=0.0) or 1.0
    # The Phase-2 vector-recall prior (RRF). Only the perception-memory hybrid path stamps it; live
    # docs never carry it. It exists to stop merge_rank from burying a doc whose relevance is SEMANTIC
    # (cross-lingual / paraphrase) rather than LEXICAL — the only thing the vector layer must earn. Its
    # scale is FIXED (2026-12-25): 1.0 is what one stored copy gets when both halves of the recall rank
    # it first. Divided by the batch's best prior, as it used to be, a document found by meaning alone
    # counted twice as much exactly when the two halves agreed on nothing.

    def composite(rel: float, rec: float, eng: float, corrob: int, rrf: float) -> float:
        # A vector-only hit has rel≈0 (that's WHY lexical missed it); lift it by its normalized RRF
        # rank-prior instead of flooring it. A strong lexical doc (rel/max_rel≈1) is unchanged — the
        # max() picks lexical. Mechanical (a max of two 0-1 normalized values); coefficients untouched.
        # A doc that DOES match lexically keeps the prior only when it is more than one stored copy
        # can earn (_prior_counts): the prior is a rank inside the index, so the index's top hit
        # scored as high as the batch's best literal match on every query.
        rel_term = (max(rel / max_rel, min(1.0, rrf / _RRF_ONE_COPY)) if rrf > 0.0 and _prior_counts(rel, rrf)
                    else (rel / max_rel))
        base = rel_term * (0.60 + 0.25 * rec + 0.15 * eng) if terms else (0.70 * rec + 0.30 * eng)
        # Cross-source corroboration is a SIGNAL, not truth: a light multiplicative nudge (max
        # ~+15% at 4+ distinct sources) so a work several sources independently surface floats up,
        # while the transparent base blend still decides. The agent re-judges via .corroboration.
        return base * (1.0 + 0.15 * min(1.0, (corrob - 1) / 3.0))

    # the documents without any relevance all score 0: recency and heat order those among themselves
    scored.sort(key=lambda s: (composite(s[1], s[2], s[3], s[4], s[5]), 0.25 * s[2] + 0.15 * s[3]), reverse=True)
    out: list[Document] = []
    for d, rel, rec, eng, corrob, rrf in scored[:limit]:
        d.metadata = {**(d.metadata or {}), "_rank": round(composite(rel, rec, eng, corrob, rrf), 3)}
        # Passive metadata stamps (Phase-A). MECHANICAL measurements the agent interprets;
        # NONE feed composite()/the ranking blend (the razor: measure, don't rank by them).
        # Each is fail-open so one signal's failure never corrupts the return for the others.
        # --- #10 freshness_days + freshness_class: mechanical age bucketing (agent interprets).
        # Already feeds ranking via _recency; these are pure metadata. Timezone-naive dates
        # handled the same way as _recency (line ~147-148).
        try:
            _dd = to_utc(d.date)
            if _dd is not None:
                _fd = round((now - _dd).total_seconds() / 86400.0, 1)
            else:
                _fd = None
            _fc = ('breaking' if _fd is not None and _fd <= 1 else
                   'recent' if _fd is not None and _fd <= 7 else
                   'current' if _fd is not None and _fd <= 30 else
                   'dated' if _fd is not None and _fd <= 365 else
                   'archival' if _fd is not None else None)
            d.metadata["freshness_days"] = _fd
            d.metadata["freshness_class"] = _fc
        except Exception:
            pass
        # --- #14 relevance_hook: EXTRACTIVE substring from the doc's own text matching
        # the query terms (empty in browse mode). Not generative — OmniSeek does not editorialize.
        try:
            d.metadata["relevance_hook"] = _extract_hook(d, terms)
        except Exception:
            pass
        # --- handles: per-doc affordance detection (pure pattern match, never a suggestion).
        # "There IS a door" (measurement), not "you SHOULD open it" (judgment).
        try:
            _h: dict[str, list[str] | bool] = {}
            _urls = [u for u in (d.media or []) + ([d.url] if d.url else []) if u]
            _trans = [u for u in _urls if any(dom in u for dom in
                      ('xiaoyuzhou.com', 'typlog.com', 'bilibili.com', 'b23.tv',
                       'podcasts.apple.com'))
                      or u.rsplit('.', 1)[-1].lower() in
                      ('mp3', 'm4a', 'wav', 'aac', 'ogg', 'flac', 'opus')]
            _capt = [u for u in _urls if 'youtube.com' in u or 'youtu.be' in u]
            # A YouTube URL is BOTH: captions when they exist (cheap), ASR when they do not.
            # Marking it captioned-only asserted a fact nobody checked, and uploaders do turn
            # captions off; an agent then read 'captioned' and never tried the path that worked.
            # handles say what you CAN do, so list both and let the caller fall through.
            _trans = _trans + [u for u in _capt if u not in _trans]
            if _trans:
                _h['transcribable'] = _trans
            if _capt:
                _h['captioned'] = _capt
            _eids = (d.metadata or {}).get('external_ids', {})
            _enrich = [v for k, v in _eids.items()
                       if k.lower() in ('doi', 'arxiv') and v]
            if _enrich:
                _h['enrichable'] = _enrich
            _h['has_comments'] = bool((d.metadata or {}).get('comments'))
            if _h.get('transcribable') or _h.get('captioned') or _h.get('enrichable') or _h['has_comments']:
                d.metadata['handles'] = _h
        except Exception:
            pass
        out.append(d)
    return out
