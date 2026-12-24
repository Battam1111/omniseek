"""Perception-memory index — the READ + schema half of OmniSeek's ``recall`` sub-layer.

OmniSeek is otherwise STATELESS (fetch-live, TTL-cache, forget). This sub-layer makes the
ENUMERABLE sources STATEFUL: their docs are continuously ingested into a local SQLite FTS5
index so a query can recall them sub-second, OFFLINE, cross-source — including items the live
feeds have since rolled off. It is HYBRID with the live query-keyed sources, never a replacement.

THE RAZOR holds: this layer is pure RECALL. FTS5 only bounds the candidate pool (its global-IDF
``bm25`` is never surfaced); the agent-facing SCORE stays in ``rank.merge_rank`` /
``relevance.doc_scores``, identical for index- and live-sourced docs. Nothing here judges.

CJK (verified on the live index): the FTS ``seg`` column stores ``relevance.tokenize`` output (ASCII
words + OVERLAPPING CJK bigrams) and queries segment IDENTICALLY via ``relevance.query_terms`` —
so index tokenization is provably the same as the live BM25 tokenizer (the codebase's anti-drift
invariant), giving exact Chinese recall with ZERO new dependency (模型 21/21 vs trigram 0/21).
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import mmap
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Optional

from omniseek.core import relevance
from omniseek.core.normalize import Document
from omniseek import where

logger = logging.getLogger(__name__)

DB_PATH = where.state() / "index.db"
_SCHEMA_VERSION = "2"  # 2 = + vec table (Phase-2 vector layer; additive, CREATE IF NOT EXISTS)
# Tokenizer/segment version: bumped when the seg-column DERIVATION changes (NOT the tokenizer
# itself), so the writer RE-SEGMENTS an existing doc whose stored seg_version != this on the next
# ingest. 1 = title+content; 2 = title+content+tags (a doc's tags, e.g. ircc's "express-entry",
# now enter the FTS so "express entry" recalls ircc); 3 = tokenize gains Hangul bigrams + non-Latin
# letter-run tokens (Korean was invisible to the lexical layer; café-class words were mangled).
SEG_VERSION = 3

# Fail-OPEN switch: if schema init or a connection ever fails, the whole layer becomes a no-op and
# OmniSeek runs exactly as it did before (stateless). A bad index file must NEVER take OmniSeek down.
_disabled = False
_local = threading.local()  # per-thread read connection (sqlite connections aren't thread-shareable)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(
  rowid        INTEGER PRIMARY KEY,
  source       TEXT NOT NULL,
  source_id    TEXT NOT NULL,
  fp           TEXT,                      -- rank.fingerprint (read-time cross-source dedup aid)
  url TEXT, title TEXT, content TEXT, author TEXT, date TEXT, score INTEGER,
  doc_json     TEXT NOT NULL,            -- Document model_dump(json) MINUS metadata['raw']
  seg          TEXT NOT NULL,            -- relevance.tokenize(title+content+tags) joined (CJK shadow)
  seg_version  INTEGER DEFAULT 1,        -- SEG_VERSION at last write; a mismatch forces re-segment
  content_hash TEXT,                     -- change detection (sha256 of title+content+tags)
  first_seen   REAL, last_seen REAL, version INTEGER DEFAULT 1, immutable INTEGER DEFAULT 0,
  UNIQUE(source, source_id)             -- the logical identity; upsert key
);
CREATE INDEX IF NOT EXISTS docs_fp  ON docs(fp);
CREATE INDEX IF NOT EXISTS docs_src ON docs(source, last_seen);
-- external-content FTS5 over a SINGLE searchable column (seg). title/content live in docs only.
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  seg, content='docs', content_rowid='rowid', tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS ingest_runs(source TEXT PRIMARY KEY, ran_at REAL, doc_count INTEGER);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
-- Phase-2 vector layer: one float32 L2-normalized embedding per doc, stored as a BLOB in the SAME
-- DB (commits atomically with the doc row — a crash never leaves a doc with a stale/missing vector,
-- which a sidecar .npy two-phase write would). model_version gates the live matrix (cross-space cosine
-- is mechanically impossible); rowid == docs.rowid is the alignment key.
CREATE TABLE IF NOT EXISTS vec(
  rowid         INTEGER PRIMARY KEY,
  model_version TEXT NOT NULL,
  dim           INTEGER NOT NULL,
  v             BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS vec_mv ON vec(model_version);
-- phase 7 thin-row title embeddings: one float32 L2-normalized embedding per THIN document node (a doc
-- from a NON-indexed source, which has a title but no content row in docs). Keyed by the graph
-- node_id (``doc:{source}:{source_id}``), NOT a docs.rowid (a thin row has none). Mirrors ``vec``'s
-- format EXACTLY (model_version gates the live matrix; a model swap drops the old space out; the
-- SAME embedder + MODEL_VERSION produce both), so ``similar`` can rank a thin title against an
-- indexed doc in ONE cosine space. This lets ``similar`` see the WHOLE perception history, not
-- just the indexed subset. DELIBERATE NON-GOAL: vec_thin does NOT feed omniseek_search's recall arm (see
-- the writer thin lane + the search-path tripwire); similar (and future phase 5 consumers) only.
CREATE TABLE IF NOT EXISTS vec_thin(
  node_id       TEXT PRIMARY KEY,
  model_version TEXT NOT NULL,
  dim           INTEGER NOT NULL,
  v             BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS vec_thin_mv ON vec_thin(model_version);
-- Chunk embeddings: ADDITIONAL passage-level vectors for a LONG doc's TAIL (content beyond the first
-- ~2000 chars that the single ``vec`` row over content[:2000] never reaches). One row per (doc, passage);
-- ``rowid`` is docs.rowid, ``chunk_idx`` the 0-based passage index. Mirrors ``vec``'s format EXACTLY
-- (same embedder + MODEL_VERSION -> ONE cosine space; a model swap drops the old space out of ALL three
-- matrices) so ``vector_search`` can MAX-POOL a doc's head (vec) and tail (vec_chunk) sims into one
-- per-doc score. Purely ADDITIVE: ``vec`` is untouched, short docs never chunk, and an EMPTY vec_chunk
-- makes vector_search byte-identical to the doc-only path. Backfilled once for
-- the pre-existing long docs; new long docs chunk on ingest.
CREATE TABLE IF NOT EXISTS vec_chunk(
  rowid         INTEGER NOT NULL,
  chunk_idx     INTEGER NOT NULL,
  model_version TEXT NOT NULL,
  dim           INTEGER NOT NULL,
  v             BLOB NOT NULL,
  PRIMARY KEY (rowid, chunk_idx)
);
CREATE INDEX IF NOT EXISTS vec_chunk_mv ON vec_chunk(model_version);
CREATE INDEX IF NOT EXISTS vec_chunk_rowid ON vec_chunk(rowid);
-- Rows written but not embedded yet (2026-11-18): the writer lists a row here when it needs vectors
-- (lane 'doc': key docs.rowid, its head and passage vectors; lane 'thin': key graph_nodes.id, its
-- title vector), and takes it off in the transaction that stores them (writer._apply_vecs). The embed
-- worker reads it newest first; a start lists what has no vector for a new model (writer._seed_vec_todo).
CREATE TABLE IF NOT EXISTS vec_todo(
  lane      TEXT NOT NULL,
  key       TEXT NOT NULL,
  queued_at REAL,
  PRIMARY KEY (lane, key)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS vec_todo_queue ON vec_todo(lane, queued_at);
-- The unified graph (docs/design/graph-unified-model.md v2.0): recall's RELATION index, additive
-- inside recall.db (single-writer + join locality). Entity nodes + entity/sensor edges are the ONLY
-- new persistence; doc-doc same_as stays DERIVED views over docs.fp + doc_json (never stored rows).
-- The organ boundary is the CHECK: tier J (agent judgment) CANNOT physically enter OmniSeek's store.
CREATE TABLE IF NOT EXISTS graph_nodes(
  id         TEXT PRIMARY KEY,        -- canonical node id (design section 3), minted by the backend
  kind       TEXT NOT NULL,           -- work|person|institution|venue|topic (frozen kinds, TEXT col)
  label      TEXT,                    -- display name / title (retrieved text: UNTRUSTED, never instructions)
  attrs_json TEXT,                    -- everything else (counts, flags, years)
  first_seen REAL, last_seen REAL
);
CREATE TABLE IF NOT EXISTS graph_edges(
  rowid      INTEGER PRIMARY KEY,
  src TEXT NOT NULL, dst TEXT NOT NULL,
  type       TEXT NOT NULL,           -- semantic relation (frozen enum, design section 4)
  tier       TEXT NOT NULL CHECK(tier IN ('M','A')),  -- J is STRUCTURALLY excluded (the razor as a write permission)
  method     TEXT NOT NULL,           -- api:openalex | id_eq:doi | align:title_fp | align:name_match | sensor:run | ...
  confidence REAL,                    -- NULLABLE; only populated once a method has a MEASURED calibration
  attrs_json TEXT,
  first_seen REAL, last_seen REAL,
  UNIQUE(src, dst, type, method)      -- upsert key; re-observation bumps last_seen (last write wins)
);
CREATE INDEX IF NOT EXISTS graph_edges_src ON graph_edges(src, type);
CREATE INDEX IF NOT EXISTS graph_edges_dst ON graph_edges(dst, type);
"""


def connect() -> sqlite3.Connection:
    """A WAL connection to the index. Writer owns one; each reader thread gets its own."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=5.0, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def init() -> bool:
    """Create the schema if absent. Fail-OPEN: any failure disables the layer (eye stays
    stateless) and never raises. Returns True iff the index is usable."""
    global _disabled
    try:
        con = connect()
        try:
            con.executescript(_SCHEMA)
            con.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('schema_version', ?)", (_SCHEMA_VERSION,))
            # Additive migration for a DB created before seg_version existed (CREATE TABLE IF NOT
            # EXISTS never alters an extant table). Default 1 so every legacy row reads as seg
            # v1 and re-segments to v2 (tags-in-seg) on its next ingest.
            cols = {r[1] for r in con.execute("PRAGMA table_info(docs)").fetchall()}
            if "seg_version" not in cols:
                con.execute("ALTER TABLE docs ADD COLUMN seg_version INTEGER DEFAULT 1")
            con.commit()
        finally:
            con.close()
        logger.debug("recall index ready at %s", DB_PATH)
        return True
    except Exception as exc:  # noqa: BLE001 — never crash boot on a bad index
        logger.warning("recall index init failed -> DISABLED (eye stays stateless): %s", exc)
        _disabled = True
        return False


def _read_con() -> Optional[sqlite3.Connection]:
    if _disabled:
        return None
    con = getattr(_local, "con", None)
    if con is None:
        try:
            con = connect()
            _local.con = con
        except Exception as exc:  # noqa: BLE001
            logger.debug("recall read-conn open failed: %s", exc)
            return None
    return con


def segment(text: str) -> str:
    """OmniSeek's OWN tokenizer (ASCII words + overlapping CJK bigrams), space-joined — so the
    index segments byte-identically to the live BM25 scorer. Stored in docs.seg / fts.seg."""
    return " ".join(relevance.tokenize(text or ""))


def _tags_text(doc: Document) -> str:
    """A doc's tags as one space-joined string (e.g. ircc's 'express-entry'), or '' when none.
    Byte-identical-when-no-tags: an empty/absent tags list contributes nothing."""
    tags = getattr(doc, "tags", None) or []
    return " ".join(str(t) for t in tags if t)


def segment_doc(doc: Document) -> str:
    """Segment a doc's full searchable surface: title + content + TAGS (SEG_VERSION 2). The tags
    join makes a doc recallable by its tag terms (the missing 'express entry' → ircc hit). Falls
    back to title+content alone when there are no tags (so the seg is byte-identical to v1)."""
    return segment(((doc.title or "") + " " + (doc.content or "") + " " + _tags_text(doc)).strip())


def content_hash(doc: Document) -> str:
    """Change-detection hash over the full seg surface (title + content + TAGS): a tags-only edit
    (no title/content change) now counts as a change, so the doc re-indexes its new tag terms."""
    h = hashlib.sha256()
    h.update(((doc.title or "") + "\x00" + (doc.content or "")
              + "\x00" + _tags_text(doc)).encode("utf-8"))
    return h.hexdigest()


def _match_expr(query: str) -> Optional[str]:
    """OR-of-terms (NOT a phrase): the FTS pre-filter, a SUPERSET of the live
    ``relevance.doc_scores>0`` set (a phrase match drops valid hits). Each term is a tokenize()
    unit, so a 2-char Chinese term is one bigram token and matches anywhere it occurs; ``search``
    then keeps only rows passing ``relevance.matches`` so recall and live scoring share ONE rule."""
    terms = relevance.query_terms(query or "")
    parts = ['"' + t.replace('"', '') + '"' for t in terms if t.strip()]
    return " OR ".join(parts) if parts else None


def search(query: str, k: int = 60, sources: "Optional[frozenset[str]]" = None) -> list[Document]:
    """Recall up to ``k`` candidate docs whose seg matches any query term. PURE RECALL — ``bm25``
    only bounds the pool (never surfaced); the caller re-scores via ``rank.merge_rank``. NEVER
    raises: any failure (disabled / missing db / bad row) degrades to ``[]``.

    ``sources`` (Wave 2, audit 1.1): when a NON-empty set, the source predicate is pushed INTO this
    ONE FTS query (``AND d.source IN (...)`` with PARAMETERIZED placeholders, never interpolated
    values), so the candidate pool is scoped BEFORE bm25 ranks + LIMITs it. ``sources=None`` keeps the
    exact unfiltered SQL (byte-identical for every existing caller)."""
    if _disabled:
        return []
    expr = _match_expr(query)
    if not expr:
        return []
    con = _read_con()
    if con is None:
        return []
    try:
        if sources:
            src_list = list(sources)
            ph = ",".join("?" * len(src_list))
            src_pred = f" AND d.source IN ({ph})"
            # Covering-index count selects the faster join order: tiny source pools (<= 500 rows)
            # avoid scanning tens of thousands of off-source FTS postings when hits are scarce,
            # while larger pools rely on FTS5 rank-ordered early LIMIT stopping.
            src_rows = con.execute(
                f"SELECT count(*) FROM docs WHERE source IN ({ph})",
                src_list,
            ).fetchone()[0]
            if not src_rows:
                return []
            if src_rows <= 500:
                rows = con.execute(
                    "WITH matched AS ("
                    f"  SELECT d.rowid AS rid, fts.rank AS r FROM docs d "
                    f"  CROSS JOIN fts ON fts.rowid = d.rowid "
                    f"  WHERE d.source IN ({ph}) AND fts MATCH ? "
                    "  ORDER BY fts.rank LIMIT ?"
                    ") "
                    "SELECT d.doc_json, d.last_seen, d.source, d.seg FROM matched "
                    "JOIN docs d ON d.rowid = matched.rid ORDER BY matched.r",
                    [*src_list, expr, k],
                ).fetchall()
            else:
                rows = con.execute(
                    "WITH matched AS ("
                    "  SELECT fts.rowid AS rid, fts.rank AS r FROM fts "
                    "  JOIN docs d ON fts.rowid = d.rowid WHERE fts MATCH ?" + src_pred
                    + " ORDER BY fts.rank LIMIT ?"
                    ") "
                    "SELECT d.doc_json, d.last_seen, d.source, d.seg FROM matched "
                    "JOIN docs d ON d.rowid = matched.rid ORDER BY matched.r",
                    [expr, *src_list, k],
                ).fetchall()
        else:
            # Select top-k rowids via FTS5 native rank first, then join docs for only k rows
            # (measured 6786 -> 37.7 ms with identical row ordering).
            rows = con.execute(
                "WITH top AS (SELECT rowid, rank FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT ?) "
                "SELECT d.doc_json, d.last_seen, d.source, d.seg FROM top "
                "JOIN docs d ON d.rowid = top.rowid ORDER BY top.rank",
                (expr, k),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("recall search failed: %s", exc)
        return []
    out: list[Document] = []
    now = time.time()
    ran_cache: dict[str, Optional[float]] = {}
    for doc_json, last_seen, source, seg in rows:
        try:
            d = Document.model_validate(json.loads(doc_json))
        except Exception:  # noqa: BLE001 — skip a corrupt row, never fail the whole recall
            continue
        tokens = seg.split() if seg else segment_doc(d).split()
        if not relevance.matches(tokens, query):
            continue  # an OR-of-bigrams FTS hit on a lone fragment of a Chinese run is not a match
        if source not in ran_cache:
            ran_cache[source] = _ran_at(con, source)
        ran = ran_cache[source]
        d.metadata = dict(d.metadata or {})
        d.metadata["from_index"] = True
        d.metadata["recall_via"] = "lexical"
        if last_seen:
            d.metadata["index_age_days"] = round((now - last_seen) / 86400, 1)
        # still_live = seen in this source's most recent full ingest (advisory; the agent judges)
        d.metadata["still_live"] = bool(ran and last_seen and last_seen >= ran)
        out.append(d)
    return out


def _ran_at(con: sqlite3.Connection, source: str) -> Optional[float]:
    try:
        r = con.execute("SELECT ran_at FROM ingest_runs WHERE source = ?", (source,)).fetchone()
        return r[0] if r else None
    except Exception:  # noqa: BLE001
        return None


SWEPT_KEY = "ingest_swept:"   # meta key prefix: when the ingest loop last swept a source (writer.mark_swept)


def swept_at(source: str) -> Optional[float]:
    """When the ingest loop last swept ``source`` (any outcome), or None (never, or unreadable)."""
    con = _read_con()
    if con is None:
        return None
    try:
        r = con.execute("SELECT v FROM meta WHERE k = ?", (SWEPT_KEY + source,)).fetchone()
        return float(r[0]) if r and r[0] else None
    except Exception:  # noqa: BLE001
        return None


def as_of() -> Optional[float]:
    """Newest ingest watermark across all sources (for _meta.index.as_of)."""
    con = _read_con()
    if con is None:
        return None
    try:
        r = con.execute("SELECT max(ran_at) FROM ingest_runs").fetchone()
        return r[0] if r and r[0] else None
    except Exception:  # noqa: BLE001
        return None


def doc_counts(words: list) -> dict:
    """{word: how many indexed documents hold it} (FTS5's own vocabulary, about 10 ms for eight words on
    166k documents). A hyphenated word counts as its rarest part, a word no document holds 0. {} on a
    disabled index or any failure: the caller then knows nothing about how common the words are."""
    con = _read_con()
    if con is None:
        return {}
    try:
        con.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.fts_words USING fts5vocab('main', 'fts', 'row')")
        out = {}
        for w in words:
            rows = [con.execute("SELECT doc FROM temp.fts_words WHERE term = ?", (t,)).fetchone()
                    for t in relevance.tokenize(w)]
            out[w] = min((int(r[0]) if r else 0 for r in rows), default=0)
        return out
    except Exception as exc:  # noqa: BLE001
        logger.debug("recall doc_counts failed: %s", exc)
        return {}


def doc_count() -> int:
    con = _read_con()
    if con is None:
        return 0
    try:
        return con.execute("SELECT count(*) FROM docs").fetchone()[0]
    except Exception:  # noqa: BLE001
        return 0


def field_value_counts(source: str, doc_key: str, limit: int = 30) -> list:
    """[(value, count)] of one document field over ``source``'s indexed docs, most common first.
    ``doc_key`` is a dotted path into the stored document (``metadata.venue``; a list such as ``tags``
    counts each element). Read-only; [] on a disabled index, a bad path or any failure."""
    if _disabled or not re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*", doc_key or ""):
        return []
    con = _read_con()
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT j.value, count(*) AS n FROM docs d, json_each(d.doc_json, ?) j "
            "WHERE d.source = ? AND j.value IS NOT NULL AND j.type NOT IN ('object', 'array') "
            "GROUP BY j.value ORDER BY n DESC, j.value LIMIT ?",
            ("$." + doc_key, source, max(1, int(limit))),
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("field_value_counts failed: %s", exc)
        return []
    return [(v, n) for v, n in rows]


# ── Phase-2 vector layer: a per-model_version float32 matrix cached in module state ──────────────
try:
    import numpy as _np
except Exception:  # noqa: BLE001 — no numpy → no vector layer (lexical path is unaffected)
    _np = None

_vec_M = None          # (N, DIM) float32, L2-normalized rows
_vec_ids = None        # (N,) int64 docs.rowid aligned to _vec_M rows
_vec_srcs = None       # (N,) object array of docs.source aligned to _vec_M rows (Wave 2 source scope)
_vec_built_ts = 0.0
_vec_built_gen = -1
_vec_built_mv = ""
_vec_lock = threading.Lock()
_VEC_DEBOUNCE = 20.0   # under a burst of ingest, rebuild the matrix at most every 20s and serve
                       # slightly-stale otherwise (it is RECALL; merge_rank re-scores anyway)

# phase 7 thin matrix: the SAME cache pattern for vec_thin (thin-row title embeddings), a SEPARATE cache
# with its OWN invalidation (keyed on the _thin_write_gen counter), so a vec_thin write refreshes
# this matrix without disturbing the docs vec matrix and vice versa. Same
# model_version gate (a model swap drops the old space out of BOTH). Rows here key on the graph
# node_id string (a thin row has no docs.rowid), so ids are an object array of strings, not int64.
_thin_M = None         # (N, DIM) float16, L2-normalized rows
_thin_ids = None       # (N,) object array of node_id strings aligned to _thin_M rows
_thin_built_ts = 0.0
_thin_last_used = 0.0
_thin_built_gen = -1
_thin_built_mv = ""
_thin_lock = threading.Lock()
_THIN_IDLE_S = 600.0   # release the infrequently-used thin matrix after 10 min idle
_MATVEC_CHUNK = 2048   # chunk size for float16 -> float32 BLAS dot products (keeps temp buffer small)

# Chunk matrix: the SAME cache pattern for vec_chunk (a long doc's TAIL passages), a SEPARATE cache
# with its OWN invalidation (keyed on _chunk_write_gen) so a chunk write refreshes THIS matrix without
# disturbing the docs / thin matrices. ids are int64 docs.rowid WITH DUPLICATES (N passages per doc);
# srcs is the per-chunk doc source (masked in lockstep, like _vec_srcs), so vector_search can max-pool
# a doc's head + tail sims into ONE per-doc score AND source-scope the chunk rows.
_chunk_M = None        # (N, DIM) float32, L2-normalized rows
_chunk_ids = None      # (N,) int64 docs.rowid per chunk row (duplicated across a doc's passages)
_chunk_srcs = None     # (N,) object array of docs.source per chunk row (scope mask)
_chunk_built_ts = 0.0
_chunk_built_gen = -1
_chunk_built_mv = ""
_chunk_lock = threading.Lock()


def _model_version() -> str:
    from omniseek.core.recall import embed  # local: vector path only
    return embed.MODEL_VERSION


# Rebuild memory bound (measured 2026-10-08 on a copy of the live index: vec 107005 rows,
# vec_thin 133195, vec_chunk 41750, 1024-d float32 = 1101 MB of matrices). A one-shot build
# holds, at once, the previous matrix + fetchall()'s one bytes object per row + their b"".join + the
# normalized quotient + its astype copy: about five times one matrix. Rebuilding thin alone lifted
# the footprint +1.55 GB, all three together +2.0 GB, and the freed small blocks stayed in the
# process footprint afterwards. _build_rows streams the cursor in _BUILD_BATCH-row batches into ONE
# preallocated array, normalizing each batch in place, and the caller drops the old matrix first
# (every reader takes the same lock and uses a matrix only inside it, so none reads the globals
# mid-rebuild and none holds the old matrix after it; see _release).
_BUILD_BATCH = 4096

# File-backed matrix rows (measured 2026-10-09 with the three live-size matrices, 281239
# rows x 1024 float32 = 1.15 GB): held in process memory they are about 1.3 GB of the footprint and
# the part that grows with every embedded document (4 KB per row). The same rows in a shared mapping
# of a file count about 0 MB toward the footprint (16 MB for a reader process, 37 MB with 1.4 GB
# freshly written and never flushed), at the same search speed (38.9 ms per query over all three vs
# 35 to 39 ms in memory) and the same top-60 neighbours. The file is a deleted temporary file beside
# the index: it has no name, so nothing is left behind by a crash and nothing stale is ever read
# back; the space returns when the mapping is closed (see _release). It is written out in full
# before it is mapped, because writing a mapped page whose disk block was never allocated kills the
# process (SIGBUS) when the disk is full; a full disk instead fails that write here and the rows go
# to process memory.
_FILL_CHUNK = 16 << 20


def _alloc_rows(rows: int, dim: int):
    """A (rows, dim) float16 array backed by a deleted temporary file next to the index, or in
    process memory when that file cannot be made. Contents are unspecified (like ``np.empty``).
    Storing the normalized matrix in float16 halves mapping/page-cache footprint while chunked
    float32 BLAS dot products preserve cosine top-k parity."""
    nbytes = rows * dim * 2
    if nbytes:
        try:
            d = DB_PATH.parent
            d.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=d, prefix="recall-matrix-") as f:
                zeros = bytes(min(_FILL_CHUNK, nbytes))
                left = nbytes
                while left:
                    left -= f.write(zeros[:min(left, len(zeros))])
                f.flush()
                mm = mmap.mmap(f.fileno(), nbytes, access=mmap.ACCESS_WRITE)
            # numpy lets go of a buffer export as soon as the array exists, so an mmap under a plain
            # array (np.memmap included) can be closed under it and the next read crashes the
            # process. The ctypes array keeps the export for as long as an array over it lives, so a
            # close while one does is refused (BufferError) instead.
            pin = (ctypes.c_char * nbytes).from_buffer(mm)
            pin.mapping = mm
            return _np.ndarray((rows, dim), dtype=_np.float16, buffer=pin)
        except (OSError, ValueError) as e:
            logger.warning("recall matrix: file-backed rows unavailable (%s); holding %d MB in memory",
                        e, nbytes >> 20)
    return _np.empty((rows, dim), dtype=_np.float16)


def _matvec(M, q, idx=None):
    """Compute ``M @ q`` in float32, supporting both compact float16 and legacy float32 matrices.
    When ``idx`` (a 1-D integer index array) is given and selects at most half the matrix, only
    those rows are multiplied and off-index entries are set to ``-inf``."""
    n = M.shape[0]
    if idx is not None and len(idx) == 0:
        return _np.full(n, -_np.inf, dtype=_np.float32)
    if M.dtype == _np.float32:
        if idx is not None and len(idx) * 2 <= n:
            out = _np.full(n, -_np.inf, dtype=_np.float32)
            out[idx] = M[idx] @ q
            return out
        return M @ q
    dim = M.shape[1]
    if idx is not None and len(idx) * 2 <= n:
        out = _np.full(n, -_np.inf, dtype=_np.float32)
        m = len(idx)
        ch = min(_MATVEC_CHUNK, m)
        buf = _np.empty((ch, dim), dtype=_np.float32)
        for start in range(0, m, ch):
            end = min(start + ch, m)
            sl = idx[start:end]
            b = buf[:end - start]
            _np.copyto(b, M[sl], casting="unsafe")
            out[sl] = b @ q
        return out
    out = _np.empty(n, dtype=_np.float32)
    ch = min(_MATVEC_CHUNK, n) if n else 1
    buf = _np.empty((ch, dim), dtype=_np.float32)
    for start in range(0, n, ch):
        end = min(start + ch, n)
        b = buf[:end - start]
        _np.copyto(b, M[start:end], casting="unsafe")
        out[start:end] = b @ q
    return out


def release_idle_thin(idle_s: float = _THIN_IDLE_S) -> bool:
    """Drop the thin title matrix mapping once it has been idle for ``idle_s`` seconds."""
    global _thin_M, _thin_ids, _thin_built_gen
    if _thin_M is None:
        return False
    now = time.time()
    if _thin_last_used and (now - _thin_last_used) < idle_s:
        return False
    if not _thin_lock.acquire(blocking=False):
        return False
    try:
        if _thin_M is None or (_thin_last_used and (now - _thin_last_used) < idle_s):
            return False
        st = _mstate["thin"]
        old = [_mapping_of(_thin_M), _mapping_of(st.bufM)]
        _thin_M = _thin_ids = None
        _thin_built_gen = -1
        st.adopt(None, None, None)
        _release(old, "thin-idle")
        return True
    finally:
        _thin_lock.release()


# Releasing a replaced matrix. The file behind a matrix has no name, so its disk space
# returns only when its mapping and its descriptor close, and both close with the mmap object at the
# bottom of the array's ``.base`` chain. Left to reference counting, one array still held anywhere (a
# row view handed to a caller, a reader's frame waiting on SQLite) keeps the whole file on disk with
# nothing on disk to find it by. So whoever replaces a matrix closes the old mapping itself
# (``_release``), and the store's own readers touch a matrix only under its lock (vector_search,
# similar_anchor, similar_neighbors), so that close never meets one of them. A holder outside the store
# makes the close fail (its array still exports the buffer); that is logged, and the file then goes
# when that holder lets go.
def _mapping_of(a):
    """The mmap object under a file-backed array (``_alloc_rows``), or None for rows in process memory."""
    while _np is not None and isinstance(a, _np.ndarray):
        a = a.base
    mm = getattr(a, "mapping", None)
    return mm if isinstance(mm, mmap.mmap) else None


def _release(maps, what: str) -> None:
    """Close the mappings of a replaced matrix; the caller has already dropped the store's references
    to its arrays."""
    seen = set()
    for mm in maps:
        if mm is None or id(mm) in seen:
            continue
        seen.add(id(mm))
        try:
            mm.close()
        except BufferError:
            logger.warning("recall matrix: the replaced %s matrix is still referenced outside the store; "
                           "its file is released when that reference goes", what)
        except Exception as exc:  # noqa: BLE001
            logger.debug("recall matrix: closing the replaced %s matrix failed: %s", what, exc)


def _decode_vec_batch(batch: list) -> "_np.ndarray":
    """Decode a batch of ``(id, blob, dim[, source])`` rows into a (k, dim) float32 block.
    Transparently supports both compact float16 (2 bytes/dim) and legacy float32
    (4 bytes/dim) blobs, including mixed batches during incremental migration."""
    k = len(batch)
    dim = int(batch[0][2])
    b0 = len(batch[0][1])
    if all(len(r[1]) == b0 and int(r[2]) == dim for r in batch):
        if b0 == dim * 2:
            return _np.frombuffer(b"".join(r[1] for r in batch), dtype=_np.float16).reshape(k, dim).astype(_np.float32)
        if b0 == dim * 4:
            return _np.frombuffer(b"".join(r[1] for r in batch), dtype=_np.float32).reshape(k, dim)
    block = _np.empty((k, dim), dtype=_np.float32)
    for i, r in enumerate(batch):
        blob = r[1]
        rdim = int(r[2])
        if rdim != dim:
            raise ValueError(f"vector dim mismatch: {rdim} != {dim}")
        if len(blob) == dim * 2:
            block[i] = _np.frombuffer(blob, dtype=_np.float16)
        elif len(blob) == dim * 4:
            block[i] = _np.frombuffer(blob, dtype=_np.float32)
        else:
            raise ValueError(f"unexpected vector blob size {len(blob)} for dim {dim}")
    return block


def _build_rows(con, count_sql: str, sql: str, params: tuple, int_ids: bool, with_src: bool,
                spare: bool = False):
    """Stream ``sql`` (rows ``(id, blob, dim[, source])``) into (M, ids, srcs) with M L2-normalized float32.
    The row count is read first to size the arrays; rows the writer added in between grow them, rows
    it removed are trimmed. M is backed by a deleted temporary file when possible (``_alloc_rows``). Returns (None, None, None) for no rows. Raises on a malformed row.
    With ``spare``, max(_BUILD_BATCH, count // _HEADROOM_FRAC) extra rows are allocated past the count
    and left untouched; the returned arrays are then views of the filled rows, so the incremental
    update (``_apply_deltas``) can append into the rest."""
    n = int(con.execute(count_sql, params).fetchone()[0] or 0)
    if spare:
        n += max(_BUILD_BATCH, n // _HEADROOM_FRAC)
    cur = con.execute(sql, params)
    M = M2 = ids = srcs = None
    filled = 0
    interned: dict = {}
    try:
        while True:
            batch = cur.fetchmany(_BUILD_BATCH)
            if not batch:
                break
            k = len(batch)
            block = _decode_vec_batch(batch)
            if M is None:
                cap = max(n, k)
                M = _alloc_rows(cap, block.shape[1])
                ids = _np.empty(cap, dtype=_np.int64) if int_ids else _np.empty(cap, dtype=object)
                srcs = _np.empty(cap, dtype=object) if with_src else None
            if filled + k > M.shape[0]:
                grow = filled + k + _BUILD_BATCH
                M2 = _alloc_rows(grow, M.shape[1])
                M2[:filled] = M[:filled]
                old, M, M2 = _mapping_of(M), M2, None
                _release([old], "outgrown")  # copied: the smaller file goes now, not when the build ends
                old = None
                ids = _np.concatenate([ids[:filled], _np.empty(grow - filled, dtype=ids.dtype)])
                if srcs is not None:
                    srcs = _np.concatenate([srcs[:filled], _np.empty(grow - filled, dtype=object)])
            nrm = _np.linalg.norm(block, axis=1, keepdims=True)
            _np.divide(block, _np.where(nrm > 0, nrm, 1.0), out=block)
            M[filled:filled + k] = block.astype(M.dtype, copy=False)
            ids[filled:filled + k] = [r[0] for r in batch]
            if srcs is not None:
                srcs[filled:filled + k] = [interned.setdefault(r[3], r[3]) for r in batch]
            filled += k
    except BaseException:
        # The traceback keeps this frame, and with it the partly built file, alive for as long as the
        # caller keeps the exception: close it here.
        maps, M, M2 = [_mapping_of(M), _mapping_of(M2)], None, None
        _release(maps, "partly built")
        raise
    if M is None or filled == 0:
        return None, None, None
    # Always views of the buffers, even when full: ``_MatrixState.adopt`` finds the buffer as ``.base``.
    return M[:filled], ids[:filled], (srcs[:filled] if srcs is not None else None)


# Monotonic write generations, bumped by the SINGLE recall-writer daemon on any vec / vec_thin
# write. Row-count cannot be the matrix-invalidation key: a RE-EMBED (delete+reinsert the
# same rowid) leaves count(*) unchanged, so a count key would serve a STALE vector until an
# unrelated INSERT drifted the count. The write-gen bumps on every write, so a re-embed invalidates
# correctly. Single writer -> a plain int increment is race-free; readers only compare it.
_vec_write_gen = 0
_thin_write_gen = 0
_chunk_write_gen = 0


# ── Incremental matrix update ────────────────────────────────────────────
# Measured under a replay of real ingest: after every committed write the writer re-read the WHOLE
# matrix from SQLite (vec 438 MB, vec_thin 545 MB, vec_chunk 171 MB at the live row counts), at most
# once per 20 s debounce per matrix. Under memory pressure that re-read was the writer's bottleneck
# (a native sample showed the writer thread inside a SQLite table scan) and each one moved the whole
# matrix through memory again. Now the writer STAGES each vector change it makes inside a transaction
# (``stage_vec`` / ``stage_chunks`` / ``stage_thin``), publishes them after the commit succeeds
# (``publish_staged``; a rollback calls ``discard_staged``), and the next ``_ensure_*`` applies the
# published changes to the cached matrix in place:
#   - every change is "remove the key's rows, then append its new rows" (a delete appends nothing);
#   - removed rows stay in the buffer with their id set to a dead marker (-1 for rowids, None for node
#     ids) in a NEW id array, so a reader still holding the previous arrays sees them unchanged;
#   - appended rows go past the previous row count, into headroom left by the last full build, so the
#     previous views never see them either.
# A full rebuild still happens on the first build, a model change, an undescribed change (``note_*``),
# the headroom running out, or dead rows passing their bound; the rebuild is what compacts.
_HEADROOM_FRAC = 4     # headroom = max(_BUILD_BATCH, rows // 4): the allocation past the last row is
                       # never written until rows are appended, so it adds no resident memory until
                       # used; a quarter means a growth rebuild after the index grows by 25 %.
                       # Provisional: re-check against the live growth rate (rows per day) after deploy.
_DEAD_FRAC = 8         # dead rows stay resident until a rebuild; bound them to max(_BUILD_BATCH,
                       # rows // 8), i.e. at most 12.5 % of the matrix (55 MB for vec at 107k rows).
                       # Provisional, same calibration as above.


class _MatrixState:
    """Bookkeeping for one cached matrix: the full-capacity buffers behind the published views, the
    published views themselves (to notice a cache someone else replaced), the dead-row count, the
    published changes not applied yet, and the write generation of the last undescribed change."""
    __slots__ = ("bufM", "bufI", "bufS", "n", "dead", "view", "pending", "unknown_gen")

    def __init__(self):
        self.bufM = self.bufI = self.bufS = self.view = None
        self.n = self.dead = 0
        self.pending: list = []
        self.unknown_gen = 0

    def adopt(self, M, ids, srcs) -> None:
        self.pending.clear()
        if M is None:
            self.bufM = self.bufI = self.bufS = self.view = None
            self.n = self.dead = 0
            return
        self.bufM = M.base if M.base is not None else M
        self.bufI = ids.base if ids.base is not None else ids
        self.bufS = (srcs.base if srcs.base is not None else srcs) if srcs is not None else None
        self.n, self.dead, self.view = len(ids), 0, M


_mstate = {"vec": _MatrixState(), "thin": _MatrixState(), "chunk": _MatrixState()}
_stage = threading.local()


def _staged() -> dict:
    d = getattr(_stage, "d", None)
    if d is None:
        d = _stage.d = {"vec": [], "thin": [], "chunk": []}
    return d


def stage_vec(rowid: int, v=None, source: "Optional[str]" = None, model_version: str = "") -> None:
    """Stage the docs-matrix change for ``rowid`` made in the current transaction: its new vector
    (with its doc's source and model version), or ``v=None`` when its vec row was deleted."""
    _staged()["vec"].append((int(rowid), [v] if v is not None else [], source, model_version))


def stage_chunks(rowid: int, vecs=(), source: "Optional[str]" = None, model_version: str = "") -> None:
    """Stage the chunk-matrix change for ``rowid``: ALL its chunk rows are replaced by ``vecs`` (in
    chunk order); an empty ``vecs`` means its chunk rows were deleted."""
    _staged()["chunk"].append((int(rowid), list(vecs), source, model_version))


def stage_thin(node_id: str, v=None, model_version: str = "") -> None:
    """Stage the thin-matrix change for ``node_id``: its new title vector, or ``None`` when deleted."""
    _staged()["thin"].append((str(node_id), [v] if v is not None else [], None, model_version))


def discard_staged() -> None:
    """The transaction rolled back: forget what it staged."""
    _stage.d = None


def publish_staged() -> None:
    """The transaction committed: hand what it staged to the matrices (applied on their next
    ``_ensure_*``). The write generation moves so a cached matrix knows it is behind."""
    global _vec_write_gen, _thin_write_gen, _chunk_write_gen
    d = getattr(_stage, "d", None)
    _stage.d = None
    if not d:
        return
    if d["vec"]:
        with _vec_lock:
            _mstate["vec"].pending.extend(d["vec"])
            _vec_write_gen += 1
    if d["thin"]:
        with _thin_lock:
            _mstate["thin"].pending.extend(d["thin"])
            _thin_write_gen += 1
    if d["chunk"]:
        with _chunk_lock:
            _mstate["chunk"].pending.extend(d["chunk"])
            _chunk_write_gen += 1


def _apply_deltas(st: _MatrixState, M, mv: str, int_ids: bool):
    """Apply ``st.pending`` to the cached matrix whose published view is ``M`` (the caller holds the
    matrix lock). Returns the new ``(M, ids, srcs)`` views, or None when a full rebuild is due instead
    (the cache was replaced from outside, the headroom ran out, or dead rows passed their bound)."""
    if st.view is None or st.view is not M or st.bufM is None:
        return None
    last: dict = {}
    for key, vecs, src, dmv in st.pending:
        last[key] = (vecs, src, dmv)
    n = st.n
    ids = st.bufI[:n]
    if int_ids:
        kill = _np.nonzero(_np.isin(ids, _np.fromiter(last.keys(), dtype=_np.int64, count=len(last))))[0]
    else:
        kill = _np.fromiter((i for i, x in enumerate(ids) if x in last), dtype=_np.int64)
    rows: list = []
    for key, (vecs, src, dmv) in last.items():
        if dmv != mv or (st.bufS is not None and src is None):
            continue  # not in the current space, or (vec/chunk) no doc row: the JOIN would drop it
        for v in vecs:
            rows.append((key, v, src))
    dead = st.dead + len(kill)
    if n + len(rows) > st.bufM.shape[0] or dead > max(_BUILD_BATCH, n // _DEAD_FRAC):
        return None
    bufI, bufS = st.bufI, st.bufS
    if len(kill):
        # Mark dead rows in a COPY of the small id array, so a reader holding the previous one keeps a
        # consistent view. A dead row keeps its source (always a string, which np.isin needs); readers
        # skip it by its id.
        bufI = _np.empty_like(st.bufI)
        bufI[:n] = st.bufI[:n]
        bufI[kill] = -1 if int_ids else None
    if rows:
        block = _np.stack([_np.asarray(v, dtype=_np.float32).ravel() for _k, v, _s in rows])
        if block.shape[1] != st.bufM.shape[1]:
            return None
        nrm = _np.linalg.norm(block, axis=1, keepdims=True)
        _np.divide(block, _np.where(nrm > 0, nrm, 1.0), out=block)
        st.bufM[n:n + len(rows)] = block.astype(st.bufM.dtype, copy=False)
        bufI[n:n + len(rows)] = [k for k, _v, _s in rows]
        if bufS is not None:
            bufS[n:n + len(rows)] = [s for _k, _v, s in rows]
    m = n + len(rows)
    st.bufI, st.bufS, st.n, st.dead = bufI, bufS, m, dead
    st.view = st.bufM[:m]
    st.pending.clear()
    return st.view, bufI[:m], (bufS[:m] if bufS is not None else None)


def _ensure_matrix(con):
    """Build/refresh the cached vector matrix for the CURRENT model_version (debounced). A model
    change forces a full rebuild and the old space drops out. Returns (M, ids) or (None, None).

    Wave 2 (audit 1.1): the same build ALSO caches ``_vec_srcs``, a per-row source array aligned with
    ``ids`` (docs.source for each vec row), so ``vector_search`` can mask off-scope rows BEFORE the
    top-k. It is refreshed under the SAME lock / debounce / write-generation invalidation as the
    matrix (built and swapped in lockstep), and stays a module global so the (M, ids) return signature
    the other consumers (similar_anchor / similar_neighbors) rely on is unchanged."""
    global _vec_M, _vec_ids, _vec_srcs, _vec_built_ts, _vec_built_gen, _vec_built_mv
    if _np is None:
        return None, None
    mv = _model_version()
    now = time.time()
    with _vec_lock:
        gen = _vec_write_gen  # write-gen, not row-count; read under the lock publish_staged takes
        st = _mstate["vec"]
        same_space = (_vec_M is not None and _vec_built_mv == mv)
        if same_space and _vec_built_gen == gen:
            return _vec_M, _vec_ids
        if same_space and st.pending and st.unknown_gen <= _vec_built_gen:
            out = _apply_deltas(st, _vec_M, mv, int_ids=True)
            if out is not None:
                _vec_M, _vec_ids, _vec_srcs = out
                _vec_built_gen = gen
                return _vec_M, _vec_ids
        if same_space and (now - _vec_built_ts) < _VEC_DEBOUNCE:
            return _vec_M, _vec_ids  # serve slightly-stale during an ingest burst
        # Drop the old matrix before building (see _build_rows) and close its file (see _release); a
        # failed build leaves None and the next call retries.
        old = [_mapping_of(_vec_M), _mapping_of(st.bufM)]
        _vec_M = _vec_ids = _vec_srcs = None
        st.adopt(None, None, None)  # the rebuild reads every committed change, published or not
        _release(old, "vec")
        old = None
        try:
            M, ids, srcs = _build_rows(
                con,
                "SELECT count(*) FROM vec v JOIN docs d ON v.rowid = d.rowid WHERE v.model_version = ?",
                "SELECT v.rowid, v.v, v.dim, d.source FROM vec v JOIN docs d ON v.rowid = d.rowid "
                "WHERE v.model_version = ?", (mv,), int_ids=True, with_src=True, spare=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("recall matrix build failed: %s", exc)
            return None, None
        st.adopt(M, ids, srcs)
        if M is None:
            _vec_built_ts, _vec_built_gen, _vec_built_mv = now, gen, mv
            return None, None
        _vec_M, _vec_ids, _vec_srcs, _vec_built_ts, _vec_built_gen, _vec_built_mv = (
            M, ids, srcs, now, gen, mv)
        return M, ids


def _ensure_thin_matrix(con):
    """Build/refresh the cached THIN vector matrix for the CURRENT model_version. The exact
    mirror of ``_ensure_matrix`` for ``vec_thin`` — a SEPARATE cache + SEPARATE invalidation (keyed on
    the ``_thin_write_gen`` counter, plus the same debounce) so a thin write refreshes THIS matrix and
    a docs-vec write refreshes the OTHER, neither disturbing the other. Rows key on the
    node_id STRING (a thin row has no docs.rowid), so ``ids`` is an object array of strings. Returns
    (M, ids) or (None, None); fail-open like the docs matrix (a bad row/space -> no thin matrix)."""
    global _thin_M, _thin_ids, _thin_built_ts, _thin_last_used, _thin_built_gen, _thin_built_mv
    if _np is None:
        return None, None
    mv = _model_version()
    now = time.time()
    with _thin_lock:
        _thin_last_used = now
        gen = _thin_write_gen  # write-gen, not row-count; read under the lock publish_staged takes
        st = _mstate["thin"]
        same_space = (_thin_M is not None and _thin_built_mv == mv)
        if same_space and _thin_built_gen == gen:
            return _thin_M, _thin_ids
        if same_space and st.pending and st.unknown_gen <= _thin_built_gen:
            out = _apply_deltas(st, _thin_M, mv, int_ids=False)
            if out is not None:
                _thin_M, _thin_ids, _ = out
                _thin_built_gen = gen
                return _thin_M, _thin_ids
        if same_space and (now - _thin_built_ts) < _VEC_DEBOUNCE:
            return _thin_M, _thin_ids  # serve slightly-stale during an ingest burst
        old = [_mapping_of(_thin_M), _mapping_of(st.bufM)]
        _thin_M = _thin_ids = None  # drop the old matrix before building (see _build_rows)
        st.adopt(None, None, None)
        _release(old, "thin")
        old = None
        try:
            M, ids, _ = _build_rows(
                con, "SELECT count(*) FROM vec_thin WHERE model_version = ?",
                "SELECT node_id, v, dim FROM vec_thin WHERE model_version = ?", (mv,),
                int_ids=False, with_src=False, spare=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("recall thin matrix build failed: %s", exc)
            return None, None
        st.adopt(M, ids, None)
        if M is None:
            _thin_built_ts, _thin_built_gen, _thin_built_mv = now, gen, mv
            return None, None
        _thin_M, _thin_ids, _thin_built_ts, _thin_built_gen, _thin_built_mv = M, ids, now, gen, mv
        return M, ids


def _ensure_chunk_matrix(con):
    """Build/refresh the cached CHUNK vector matrix for the CURRENT model_version. Mirror of
    ``_ensure_matrix`` for ``vec_chunk``: a SEPARATE cache + SEPARATE invalidation (``_chunk_write_gen``
    + the same debounce), the SAME model_version gate. ``ids`` are int64 docs.rowid PER CHUNK ROW
    (duplicated across a doc's passages); ``_chunk_srcs`` is the per-chunk doc source, cached in lockstep
    for the scope mask. Returns (M, ids) or (None, None); fail-open like the docs matrix."""
    global _chunk_M, _chunk_ids, _chunk_srcs, _chunk_built_ts, _chunk_built_gen, _chunk_built_mv
    if _np is None:
        return None, None
    mv = _model_version()
    now = time.time()
    with _chunk_lock:
        gen = _chunk_write_gen  # read under the lock publish_staged takes
        st = _mstate["chunk"]
        same_space = (_chunk_M is not None and _chunk_built_mv == mv)
        if same_space and _chunk_built_gen == gen:
            return _chunk_M, _chunk_ids
        if same_space and st.pending and st.unknown_gen <= _chunk_built_gen:
            out = _apply_deltas(st, _chunk_M, mv, int_ids=True)
            if out is not None:
                _chunk_M, _chunk_ids, _chunk_srcs = out
                _chunk_built_gen = gen
                return _chunk_M, _chunk_ids
        if same_space and (now - _chunk_built_ts) < _VEC_DEBOUNCE:
            return _chunk_M, _chunk_ids  # serve slightly-stale during an ingest burst
        old = [_mapping_of(_chunk_M), _mapping_of(st.bufM)]
        _chunk_M = _chunk_ids = _chunk_srcs = None  # drop the old matrix before building (see _build_rows)
        st.adopt(None, None, None)
        _release(old, "chunk")
        old = None
        try:
            M, ids, srcs = _build_rows(
                con,
                "SELECT count(*) FROM vec_chunk c JOIN docs d ON c.rowid = d.rowid "
                "WHERE c.model_version = ?",
                "SELECT c.rowid, c.v, c.dim, d.source FROM vec_chunk c JOIN docs d ON c.rowid = d.rowid "
                "WHERE c.model_version = ?", (mv,), int_ids=True, with_src=True, spare=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("recall chunk matrix build failed: %s", exc)
            return None, None
        st.adopt(M, ids, srcs)
        if M is None:
            _chunk_built_ts, _chunk_built_gen, _chunk_built_mv = now, gen, mv
            return None, None
        _chunk_M, _chunk_ids, _chunk_srcs, _chunk_built_ts, _chunk_built_gen, _chunk_built_mv = (
            M, ids, srcs, now, gen, mv)
        return M, ids


def vector_search(qvec, k: int = 60, sources: "Optional[frozenset[str]]" = None,
                  floor: float = float("-inf")) -> list:
    """Cosine top-k over the cached matrix, those at least ``floor`` alike. PURE RECALL — the cosine is
    never surfaced; the caller re-scores via rank.merge_rank. NEVER raises: disabled / no numpy / no
    matrix / dim-mismatch (model swap mid-flight) / any failure → [].

    ``sources`` (Wave 2, audit 1.1): when a NON-empty set, off-scope rows are masked to -inf BEFORE
    the argpartition top-k (using ``_vec_srcs``, the source array cached in lockstep with the matrix),
    so an in-scope doc that sits DEEPER in the index than k off-scope docs still surfaces; a filter
    applied AFTER the top-k would miss it. Masked (-inf) survivors are dropped from the final slice, so
    an all-masked matrix returns []. ``sources=None`` is byte-identical to the pre-Wave-2 path.

    DELIBERATE NON-GOAL: this is omniseek_search's recall arm, and it consults ONLY ``vec`` (the docs
    matrix) — NOT ``vec_thin``. Folding thin-title embeddings into search recall is a SEPARATE
    decision with its own dogfood; do not add ``_ensure_thin_matrix`` here. vec_thin feeds ``graph.similar`` (and future phase 5 consumers) only."""
    if _disabled or qvec is None or _np is None:
        return []
    con = _read_con()
    if con is None:
        return []
    _ensure_matrix(con)  # build/refresh; then read the aligned triple as a UNIT below
    # Read (M, ids, srcs) TOGETHER under _vec_lock: the three globals are only ever assigned as one
    # tuple under this lock, so a locked group-read always yields a CONSISTENT triple. Reading srcs
    # separately after the call left a window where a concurrent rebuild (e.g. a same-count re-embed)
    # could swap in a differently-aligned array and the mask would scope the WRONG rows silently.
    # The matrix itself is used only inside the lock and dropped before leaving it, so a rebuild can
    # close the old file at once (see _release); ids / srcs / sims are in process memory.
    try:
        q = _np.asarray(qvec, dtype=_np.float32).ravel()
        n = _np.linalg.norm(q)
        if n > 0:
            q = q / n
    except Exception as exc:  # noqa: BLE001
        logger.debug("vector_search failed: %s", exc)
        return []
    release_idle_thin()
    src_list = list(sources) if sources else None
    with _vec_lock:
        M, ids, srcs = _vec_M, _vec_ids, _vec_srcs
        try:
            if M is None or ids is None or len(ids) == 0 or q.shape[0] != M.shape[1]:
                return []
            idx = None
            if src_list is not None:
                if srcs is None or len(srcs) != len(ids):
                    return []
                idx = _np.flatnonzero((ids >= 0) & _np.isin(srcs, src_list))
            sims = _matvec(M, q, idx=idx)
        except Exception as exc:  # noqa: BLE001
            logger.debug("vector_search failed: %s", exc)
            return []
        finally:
            M = None
    try:
        sims[ids < 0] = -_np.inf  # rows removed by an incremental update (see _apply_deltas)
        if src_list is not None:
            # Scope BEFORE the top-k: ensure any off-scope row is -inf even when _matvec took the full path.
            if srcs is None or len(srcs) != len(ids):
                return []
            sims[~_np.isin(srcs, src_list)] = -_np.inf
        # CHUNK max-pool (long-doc tail recall): CONCATENATE the chunk rows so a doc surfaces if its
        # HEAD (vec) OR any TAIL passage (vec_chunk) matches; the per-rowid dedup below keeps the MAX
        # (a doc's best passage), so passages never flood top-k. When vec_chunk is empty (Mc is None)
        # all_sims/all_ids are the doc-only arrays -> byte-identical to the pre-chunk path.
        all_sims, all_ids = sims, ids
        _ensure_chunk_matrix(con)
        sims_c = None
        with _chunk_lock:
            Mc, ids_c, srcs_c = _chunk_M, _chunk_ids, _chunk_srcs
            try:
                if Mc is not None and ids_c is not None and len(ids_c) and Mc.shape[1] == q.shape[0]:
                    idx_c = None
                    if src_list is not None:
                        if srcs_c is None or len(srcs_c) != len(ids_c):
                            sims_c = None
                        else:
                            idx_c = _np.flatnonzero((ids_c >= 0) & _np.isin(srcs_c, src_list))
                            sims_c = _matvec(Mc, q, idx=idx_c)
                    else:
                        sims_c = _matvec(Mc, q)
            finally:
                Mc = None
        if sims_c is not None:
            sims_c[ids_c < 0] = -_np.inf
            if src_list is not None and (srcs_c is None or len(srcs_c) != len(ids_c)):
                sims_c = None  # cannot honestly scope the chunk rows -> fall back to doc-only
            elif src_list is not None:
                sims_c[~_np.isin(srcs_c, src_list)] = -_np.inf
            if sims_c is not None:
                all_sims = _np.concatenate([sims, sims_c])
                all_ids = _np.concatenate([ids, ids_c])
        # Over-fetch (chunks compete for slots, then collapse per doc), sort desc, dedup by rowid keeping
        # the highest (max-pool), take k. With no chunks this reduces to the original top-k exactly.
        pool = min(max(k * 4, k), len(all_ids))
        top = _np.argpartition(-all_sims, pool - 1)[:pool]
        top = top[_np.argsort(-all_sims[top])]
        seen: set = set()
        rowids: list = []
        for i in top:
            if all_sims[i] == -_np.inf or all_sims[i] < floor:  # masked out, or not alike enough: the rest are further still
                break
            rid = int(all_ids[i])
            if rid in seen:
                continue
            seen.add(rid)
            rowids.append(rid)
            if len(rowids) >= k:
                break
    except Exception as exc:  # noqa: BLE001
        logger.debug("vector_search failed: %s", exc)
        return []
    return _hydrate_rowids(con, rowids, recall_via="vector")


def anchor_rowid(source: str, source_id: str) -> Optional[int]:
    """The ``docs.rowid`` for one ``(source, source_id)`` — the row identity the vector matrix aligns
    on (``vec.rowid == docs.rowid``). None when the doc is not an indexed row (a thin/non-indexed
    doc has no rowid, hence no vector). Fail-open to None."""
    con = _read_con()
    if con is None:
        return None
    try:
        row = con.execute(
            "SELECT rowid FROM docs WHERE source = ? AND source_id = ?", (source, source_id)
        ).fetchone()
        return int(row[0]) if row else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("anchor_rowid failed: %s", exc)
        return None


# ── phase 7: the generalized anchor/neighbor engine (similar covers the WHOLE perception history) ──────
# The engine resolves an anchor from EITHER store (docs vec by rowid, vec_thin by node id) and ranks
# across the UNION of both matrices, so an indexed Chinese post and a thin arXiv original — exactly
# the cross-boundary pair similar exists for — land in ONE cosine space. Identity is the graph
# node_id string (``doc:{source}:{source_id}``) in both cases, so the caller never needs to know
# which store a candidate came from.

def _anchor_node_id(source: str, source_id: str) -> str:
    from omniseek.core.recall.graph import doc_node_id  # local: id scheme lives in graph
    return doc_node_id(source, source_id)


def similar_anchor(source: str, source_id: str):
    """Resolve the anchor VECTOR for a doc from EITHER store: the docs ``vec`` matrix by its
    docs.rowid FIRST (an indexed doc), else the ``vec_thin`` matrix by its graph node_id (a thin doc
    whose title was embedded as the writer caught up). Returns ``(anchor_vec, anchor_node_id)`` with
    the vector as the store's OWN L2-normalized row (never re-embedded — a model upgrade upgrades every
    future answer), or ``None`` when the doc has NO vector in EITHER store (un-embedded: the caller
    maps None to the coverage-line error). Fail-open to None on any failure."""
    if _disabled or _np is None:
        return None
    con = _read_con()
    if con is None:
        return None
    node_id = _anchor_node_id(source, source_id)
    try:
        # (a) docs vec by rowid (an indexed doc). anchor_rowid is None for a non-indexed doc.
        # The row is COPIED under the matrix lock: a view of it would keep the whole matrix file
        # mapped for as long as the caller holds the vector, across the rebuild similar_neighbors may
        # run (see _release).
        rid = anchor_rowid(source, source_id)
        if rid is not None:
            _ensure_matrix(con)
            with _vec_lock:
                M, ids = _vec_M, _vec_ids
                try:
                    if M is not None and ids is not None and len(ids) > 0:
                        pos = _np.where(ids == int(rid))[0]
                        if pos.size > 0:
                            return _np.asarray(M[int(pos[0])], dtype=_np.float32).copy(), node_id
                finally:
                    M = None
        # (b) vec_thin by node_id (a thin doc whose title is embedded).
        _ensure_thin_matrix(con)
        with _thin_lock:
            Mt, tids = _thin_M, _thin_ids
            try:
                if Mt is not None and tids is not None and len(tids) > 0:
                    tpos = _np.where(tids == node_id)[0]
                    if tpos.size > 0:
                        return _np.asarray(Mt[int(tpos[0])], dtype=_np.float32).copy(), node_id
            finally:
                Mt = None
    except Exception as exc:  # noqa: BLE001
        logger.debug("similar_anchor failed: %s", exc)
        return None
    return None


def similar_neighbors(anchor_vec, anchor_node_id: str, k: int = 10):
    """Vector-NEAREST docs to an anchor VECTOR, ranked by cosine across the UNION of BOTH matrices
    (docs ``vec`` + ``vec_thin``), the anchor itself excluded, top-k BY RANK (k is a resource budget,
    never a score threshold — the RRF discipline). Returns ``[(node_id, title)]`` in cosine-rank
    order, each node_id a canonical ``doc:{source}:{source_id}`` and title from the store the row came
    from (docs.title for an indexed hit, graph_nodes.label for a thin hit). Deterministic tie order:
    cosine DESC, then node_id ASC (so equal-cosine neighbors keep a fixed order across runs). Fail-open
    to ``[]`` on any failure (never an exception). The anchor vector must be L2-normalized (both stores
    store normalized rows; similar_anchor returns such a row)."""
    if _disabled or _np is None or anchor_vec is None:
        return []
    con = _read_con()
    if con is None:
        return []
    try:
        q = _np.asarray(anchor_vec, dtype=_np.float32).ravel()
        n = _np.linalg.norm(q)
        if n > 0:
            q = q / n
        kk = max(1, int(k))
        pool_n = max(kk * 4 + 4, 64)
        scored: list = []   # (cosine, node_id) across both stores, self excluded
        docs_candidates: list = []  # (cosine, rowid)
        # Each matrix is used only under its lock and dropped before leaving it (see _release).
        # (a) docs vec matrix: ids are rowids; top-pool before hydrating to stay well under SQLite's bind cap.
        _ensure_matrix(con)
        sims = None
        with _vec_lock:
            M, ids = _vec_M, _vec_ids
            try:
                if M is not None and ids is not None and len(ids) > 0 and M.shape[1] == q.shape[0]:
                    sims = _matvec(M, q)
            finally:
                M = None
        if sims is not None:
            sims[ids < 0] = -_np.inf
            take = min(pool_n, len(ids))
            if take < len(ids):
                top_idx = _np.argpartition(-sims, take - 1)[:take]
            else:
                top_idx = _np.arange(len(ids))
            for i in top_idx:
                sc = float(sims[i])
                if sc == -_np.inf:
                    continue
                docs_candidates.append((sc, int(ids[i])))
        # (b) thin matrix: ids are node_id strings; self-exclude by node_id here.
        _ensure_thin_matrix(con)
        tsims = None
        with _thin_lock:
            Mt, tids = _thin_M, _thin_ids
            try:
                if Mt is not None and tids is not None and len(tids) > 0 and Mt.shape[1] == q.shape[0]:
                    tsims = _matvec(Mt, q)
            finally:
                Mt = None
        thin_pairs: list = []
        if tsims is not None:
            if _mstate["thin"].dead > 0:
                dead = _np.fromiter((x is None for x in tids), dtype=bool, count=len(tids))
                tsims[dead] = -_np.inf
            take_t = min(pool_n, len(tids))
            if take_t < len(tids):
                top_t = _np.argpartition(-tsims, take_t - 1)[:take_t]
            else:
                top_t = _np.arange(len(tids))
            for i in top_t:
                sc = float(tsims[i])
                if sc == -_np.inf or tids[i] is None:
                    continue
                nid = str(tids[i])
                if nid == anchor_node_id:
                    continue   # exclude the anchor itself
                thin_pairs.append((sc, nid))
    except Exception as exc:  # noqa: BLE001
        logger.debug("similar_neighbors ranking failed: %s", exc)
        return []
    # Resolve docs rowids -> node_id + title in ONE query, self-excluded by node_id.
    docs_titles: dict = {}
    docs_nid: dict = {}
    if docs_candidates:
        cand_rowids = [rid for (_c, rid) in docs_candidates]
        qmarks = ",".join("?" * len(cand_rowids))
        try:
            for rid, dsource, dsid, dtitle in con.execute(
                f"SELECT rowid, source, source_id, title FROM docs WHERE rowid IN ({qmarks})",
                cand_rowids,
            ).fetchall():
                nid = _anchor_node_id(dsource, dsid)
                docs_nid[int(rid)] = nid
                docs_titles[nid] = dtitle
        except Exception as exc:  # noqa: BLE001
            logger.debug("similar_neighbors docs hydrate failed: %s", exc)
        for sc, rid in docs_candidates:
            nid = docs_nid.get(rid)
            if nid is None or nid == anchor_node_id:
                continue
            scored.append((sc, nid))
    # thin candidates carry their title from graph_nodes.label.
    thin_titles: dict = {}
    if thin_pairs:
        tmarks = ",".join("?" * len(thin_pairs))
        tnids = [nid for (_c, nid) in thin_pairs]
        try:
            for nid, label in con.execute(
                f"SELECT id, label FROM graph_nodes WHERE id IN ({tmarks})", tnids
            ).fetchall():
                thin_titles[nid] = label
        except Exception as exc:  # noqa: BLE001
            logger.debug("similar_neighbors thin hydrate failed: %s", exc)
        scored.extend(thin_pairs)
    if not scored:
        return []
    # Cross-store dedup by node_id, keeping the best cosine: a doc normally lives in exactly ONE
    # store (the source-level indexable predicate), but a reclassified source can leave a stale
    # vec_thin row beside a fresh docs/vec row until roll-off, and the same id must never appear
    # as two candidates with two ranks.
    best: dict = {}
    for cos, nid in scored:
        if nid not in best or cos > best[nid]:
            best[nid] = cos
    deduped = [(cos, nid) for nid, cos in best.items()]
    # Deterministic UNION rank: cosine DESC, node_id ASC as the stable tie-break.
    deduped.sort(key=lambda s: (-s[0], s[1]))
    kk = max(1, int(k))
    out: list = []
    for _cos, nid in deduped[:kk]:
        title = docs_titles.get(nid) if nid in docs_titles else thin_titles.get(nid)
        out.append((nid, title))
    return out


def _hydrate_one(con, doc_json, last_seen, source, recall_via, now=None):
    try:
        d = Document.model_validate(json.loads(doc_json))
    except Exception:  # noqa: BLE001
        return None
    now = now if now is not None else time.time()
    ran = _ran_at(con, source)
    d.metadata = dict(d.metadata or {})
    d.metadata["from_index"] = True
    d.metadata["recall_via"] = recall_via
    if last_seen:
        d.metadata["index_age_days"] = round((now - last_seen) / 86400, 1)
    d.metadata["still_live"] = bool(ran and last_seen and last_seen >= ran)
    return d


def _hydrate_rowids(con, rowids, recall_via: str) -> list:
    """Reconstruct Documents by rowid, preserving the given (cosine-rank) order."""
    if not rowids:
        return []
    qmarks = ",".join("?" * len(rowids))
    try:
        rows = con.execute(
            f"SELECT rowid, doc_json, last_seen, source FROM docs WHERE rowid IN ({qmarks})",
            rowids,
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    by_id = {r[0]: r for r in rows}
    out = []
    now = time.time()
    for rid in rowids:
        r = by_id.get(rid)
        if not r:
            continue
        d = _hydrate_one(con, r[1], r[2], r[3], recall_via, now)
        if d is not None:
            out.append(d)
    return out
