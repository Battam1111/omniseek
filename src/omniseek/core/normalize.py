"""Unified document model for all OmniSeek sources.

Every adapter returns content normalized to Document so downstream
processing doesn't care whether content came from Reddit, Zhihu, or arXiv.
"""

from __future__ import annotations

import re
from datetime import date as _date, datetime, timedelta, timezone
from typing import Annotated, Any, Optional

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


# Ranking / recall TELEMETRY that rank.py + recall/ leak into a doc's metadata: read ONLY inside the
# pipeline that BUILDS a ranked result (to compute _rank / merge / live_sources), never by a consumer
# of the RETURNED doc (verified 2026-07-04: every read-site is in rank.py / recall / curator ingest,
# all UPSTREAM of to_tool_dict). So to_tool_dict drops it from the DEFAULT agent
# projection (~25% of a ranked doc, the same "write-only weight" principle it already applies to
# metadata['raw']); debug=True keeps it for the /eye-fix rank-analysis case. NOT listed here (the
# agent SIGNAL, always kept): _rank (re-sort), also_in (independent-upstream count), seen_before /
# first_seen_at (memory), and every source-native field (arxiv_id, upvotes, citations, doi, ...).
_META_TELEMETRY = frozenset({
    "recall_rrf", "merge_basis", "index_age_days", "still_live", "from_index",
    "recall_via", "freshness_days", "freshness_class", "relevance_hook", "live_sources",
})


# ── lenient tool-arg coercion (borrowed: exa-mcp validation.ts) ─────────────────────────────────
def _coerce_int(v: Any) -> Any:
    """Accept '10' / 10.0 for an int param. LLMs routinely pass numbers as strings → a hard
    ValidationError that wastes the whole tool call. Non-coercible values pass through so the real
    int validator still raises a clear message."""
    if isinstance(v, str):
        s = v.strip()
        try:
            return int(s)
        except ValueError:
            try:
                return int(float(s))
            except ValueError:
                return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def _coerce_bool(v: Any) -> Any:
    """Accept 'true'/'false'/'1'/'0'/'yes'/'no' (any case) for a bool param."""
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1", "yes", "y", "on"):
            return True
        if s in ("false", "0", "no", "n", "off", ""):
            return False
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    return v


LenientInt = Annotated[int, BeforeValidator(_coerce_int)]
LenientBool = Annotated[bool, BeforeValidator(_coerce_bool)]


# ── moments: the ONE place an upstream time becomes a comparable moment ─────────────────────────
# A number at or above this is Unix MILLISECONDS, below it Unix seconds. 10**11 s is the year 5138, so
# no real seconds stamp reaches it; Unix seconds reach 10**10 only in 2286, and every millisecond stamp
# after 1973-03-03 is already above 10**11.
_MS_FROM = 10 ** 11
# A day with no time of day (the month-name forms are what web-search backends give as a hit's
# ``page_age``: "April 30, 2025", "30 Apr 2025") reads as that day 00:00 UTC, never with the time of now.
_DATE_FORMATS = ("%Y-%m-%d", "%Y-%m", "%Y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y")
# "N minutes/hours/days/weeks ago" (a web-search hit's page_age): that long before now.
_AGO_RE = re.compile(r"(\d+)\s+(minute|hour|day|week)s?\s+ago", re.IGNORECASE)
_AGO_UNIT_S = {"minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400}


def to_utc(v: Any) -> Optional[datetime]:
    """Any upstream time as an aware UTC datetime, or None when it is not one (never raises).

    datetime: a naive one is read as UTC, an aware one converted to UTC. date: that day 00:00 UTC.
    int / float: Unix seconds, or milliseconds when it is at least ``_MS_FROM`` (bool is not a number
    here). str: stripped, then ``datetime.fromisoformat`` (3.11+: ``Z``, ``+0800``, fractions, a bare
    date, ``YYYYMMDD``; a lowercase ``t`` / ``z`` too), then ``YYYY-MM-DD`` (unpadded too), ``YYYY-MM``,
    ``YYYY`` and the month-name days (``April 30, 2025``, ``Apr 30, 2025``, ``30 April 2025``,
    ``30 Apr 2025``), then ``N minutes/hours/days/weeks ago`` (from now). A day without a time of day is
    that day 00:00 UTC, never the time of now. A date inside a URL is the source's job; it hands the
    result here."""
    try:
        if isinstance(v, datetime):
            return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)
        if isinstance(v, _date):
            return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return datetime.fromtimestamp(v / 1000 if abs(v) >= _MS_FROM else v, tz=timezone.utc)
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return None
            try:  # RFC 3339 allows a lowercase t and z; fromisoformat takes only the uppercase ones
                return to_utc(datetime.fromisoformat(s.upper()))
            except ValueError:
                pass
            for fmt in _DATE_FORMATS:
                try:
                    return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
            m = _AGO_RE.fullmatch(s)
            if m:
                return datetime.now(timezone.utc) - timedelta(seconds=int(m.group(1)) * _AGO_UNIT_S[m.group(2).lower()])
    except (ValueError, OverflowError, OSError, TypeError):
        return None
    return None


def _doc_date(v: Any) -> Any:
    """Document.date always leaves as aware UTC; what to_utc cannot read goes on to pydantic."""
    if v is None:
        return None
    m = to_utc(v)
    return v if m is None else m


# ── block detection (borrowed: crawl4ai antibot_detector + OmniSeek's own 风控 texts) ────────────
# A fetch that comes back EMPTY but whose RAW page matches one of these is a BLOCK, not authoritative
# 'no results'. Lets an adapter LABEL a [] as a block (surface + pace/retry) instead of silently
# treating it as 'nothing there' — the gap-③ false-empty's detect-half.
_BLOCK_MARKERS = (
    "just a moment", "attention required", "checking your browser", "verify you are human",
    "enable javascript and cookies", "access denied", "403 forbidden", "unusual traffic",
    "are you a robot", "captcha", "cf-chl", "__cf_chl", "ddos-guard",
    "访问频次异常", "操作太频繁", "请稍候再试", "请稍后再试", "您两次操作间隔", "人机验证",
    "拖动滑块", "访问链接异常", "检测到非正常操作", "账号异常",
)


def is_blocked(text: str) -> tuple[bool, str]:
    """Heuristic: does this page look BLOCKED (anti-bot / captcha / flood-control) vs genuinely
    empty? Returns (True, marker) on a block signal else (False, ''). Pure, zero-dependency."""
    if not text:
        return False, ""
    low = text.lower()
    for m in _BLOCK_MARKERS:
        if m in low:
            return True, m
    if len(text) < 600 and ("challenge-platform" in low or "/cdn-cgi/challenge" in low):
        return True, "short_challenge_shell"
    return False, ""


# ── base64-image hygiene (borrowed: Steel stripBase64Images) ──────────────────────────────────
_DATA_IMG_MD = re.compile(r"(!\[[^\]]*\])\(\s*data:image/[^)]*?;base64,[^)]*\)", re.IGNORECASE)
# The same picture still in its tag: src="data:..." or src='data:...' (html_to_md).
_DATA_SRC = re.compile(r"""(\bsrc\s*=\s*)(?:"\s*data:[^"]*"|'\s*data:[^']*')""", re.IGNORECASE)


def strip_base64_images(md: str) -> str:
    """Replace an inline base64 data-URI image in markdown -- ``![alt](data:image/...;base64,<blob>)``
    -- with a placeholder, so a hundreds-of-KB blob never inlines into content (it would eat the
    content[:2000] preview + poison the recall vector). Alt text is preserved. Pure, no I/O."""
    if not md or "base64," not in md:
        return md
    return _DATA_IMG_MD.sub(r"\1(<base64-image-removed>)", md)


# ── HTML fragment -> plain text: the ONE tag-strip every adapter calls ────────────────────────────
# A field that carries a bit of markup (a JATS abstract, an RSS summary, a job description, a title
# with <b> highlights) goes through html_fragment_text; a WHOLE page goes through
# web_fallback._extract_text instead (it drops page chrome and returns Markdown).
# Inline markup sits inside a word or phrase, so it is unwrapped without a break ("H<sub>2</sub>O"
# stays "H2O", a highlight "<b>neur</b>al" stays one word); every other tag is a break (a space).
# Matched on the local name, so a JATS "<jats:italic>" counts as "italic".
_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "dfn", "em", "font", "i", "kbd", "mark",
    "q", "s", "samp", "small", "span", "strike", "strong", "sub", "sup", "time", "tt", "u", "var",
    "wbr", "bold", "italic", "monospace", "sc", "underline", "xref", "ext-link", "named-content",
    "styled-content",
})
_DROP_TAGS = ("script", "style", "noscript", "template")
_bs4_quiet = False


def author_line(names: Any, head: int = 25, tail: int = 5) -> Optional[str]:
    """Every author in order, as one line (a paper's senior author is usually last, so a cut after the
    first few loses the person looked for); only a list longer than head + tail is shortened, in its
    middle and with the count. None when there is no name. Pure."""
    out = [str(n).strip() for n in (names or []) if n and str(n).strip()]
    if len(out) > head + tail:
        out = out[:head] + [f"... ({len(out)} authors) ..."] + out[-tail:]
    return ", ".join(out) or None


def html_fragment_text(fragment: Any) -> str:
    """Plain text of an HTML (or JATS / other XML-ish) fragment: tags removed, every entity decoded
    (``&amp;`` -> ``&``, ``&#8217;`` -> the apostrophe), script / style / comments dropped, all
    whitespace collapsed to single spaces. "" for a non-string or blank input. Pure, no I/O."""
    global _bs4_quiet
    if not isinstance(fragment, str) or not fragment.strip():
        return ""
    from bs4 import BeautifulSoup
    if not _bs4_quiet:
        # A short fragment that looks like a URL / file name, or a JATS document with an XML
        # declaration, is still meant as markup here: bs4's guesses about it are noise.
        import warnings
        from bs4 import MarkupResemblesLocatorWarning, XMLParsedAsHTMLWarning
        warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)
        warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)
        _bs4_quiet = True
    soup = BeautifulSoup(fragment, "html.parser")
    for tag in soup(_DROP_TAGS):
        tag.decompose()
    for tag in soup.find_all(lambda t: t.name.rsplit(":", 1)[-1].lower() in _INLINE_TAGS):
        tag.unwrap()
    soup.smooth()
    return " ".join(soup.get_text(" ").split())


def html_to_md(html: str) -> str:
    """HTML -> Markdown for ``Document.content``: the one conversion every source uses. Raises what
    markdownify raises; each caller falls back to its own plain text. ``_`` and ``*`` stay as written:
    markdownify escapes them by default for text that goes back into a Markdown renderer, which nothing
    here does, and the escapes turned every identifier in prose into ``num\\_max\\_tokens``, which no
    grep and no search finds (reported 2026-12-17 on a DeepEP source file). A picture written into its
    own ``src`` (a data: address, base64 or a whole SVG spelled out) keeps its alt text only: one blog's
    SVGs filled every grep window of the page."""
    from markdownify import markdownify
    html = _DATA_SRC.sub(r'\1"inline-image-removed"', html)
    return markdownify(html, heading_style="ATX", escape_asterisks=False, escape_underscores=False).strip()


# ── declarative HTML extraction (borrowed: crawl4ai JsonCssExtractionStrategy, MINUS eval/LLM) ──
def schema_extract(html: str, schema: dict) -> list[dict]:
    """Declarative HTML → list[dict] via CSS selectors. ``schema`` =
    ``{item_selector, fields: {name: {selector?, attr?}}}``: each ``item_selector`` match yields one
    dict of fields; ``attr`` is 'text' (default) | 'html' | any HTML attribute name; a missing
    ``selector`` reads the item element itself. Lets a scrape source be declared as DATA instead of
    hand-written BeautifulSoup. ZERO code execution — crawl4ai's ``_compute_field`` eval path is
    deliberately NOT ported (it was an injection face)."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html or "", "lxml")
    item_sel = schema.get("item_selector")
    items = soup.select(item_sel) if item_sel else [soup]
    fields = schema.get("fields") or {}
    out: list[dict] = []
    for it in items:
        row: dict = {}
        for name, spec in fields.items():
            sel = spec.get("selector") if isinstance(spec, dict) else spec
            el = it.select_one(sel) if sel else it
            if el is None:
                row[name] = None
                continue
            attr = (spec.get("attr") if isinstance(spec, dict) else None) or "text"
            if attr == "text":
                row[name] = el.get_text(" ", strip=True)
            elif attr == "html":
                row[name] = str(el)
            else:
                row[name] = el.get(attr)
        out.append(row)
    return out


class Signal(BaseModel):
    """One named, source-reported mechanical FACT about a document: a count, a rating, a salary.
    Not a judgment. OmniSeek records what a source asserted (with provenance); the agent / the
    ranker decide what it is worth (see docs/PHILOSOPHY.md)."""

    model_config = ConfigDict(frozen=True)

    value: Optional[float] = None      # the number a source reported (None if the source had none)
    kind: str = 'other'                # semantic class: engagement | citation | compensation | other
    computed_by: str = ''              # provenance, e.g. source:reddit/score
    unit: Optional[str] = None         # e.g. SGD/month, citations, stars


# Signal kinds the ranker treats as ATTENTION (social counts AND citations). compensation / other are NOT attention.
_ATTENTION_KINDS = frozenset({'engagement', 'citation'})


class Document(BaseModel):
    """Normalized representation of content from any OmniSeek source."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    # Identity
    source: str = Field(description="Source identifier, e.g. 'reddit', 'zhihu', 'arxiv'")
    source_id: str = Field(description="Source-specific ID (post id, paper id, etc.)")
    url: str = Field(description="Canonical URL")

    # Content
    title: str
    content: str = Field(description="Main content as Markdown")
    author: Optional[str] = None
    date: Annotated[Optional[datetime], BeforeValidator(_doc_date)] = None

    # Discovery signals: named, source-reported FACTS (a count, a citation tally, a salary), each
    # with provenance + a semantic kind. Never a judgment: the agent / the ranker decide worth.
    # No fused score / relevance scalar (see docs/PHILOSOPHY.md).
    signals: dict[str, Signal] = Field(default_factory=dict)

    # Categorization
    tags: list[str] = Field(default_factory=list)

    # Multimodal — image/video URLs from the source (a vision-capable agent can view these)
    media: list[str] = Field(default_factory=list)

    # Free-form per-source metadata. Convention: metadata["raw"] holds the source's
    # original payload — a lossless escape hatch under the normalized view.
    metadata: dict[str, Any] = Field(default_factory=dict)

    def to_markdown(self) -> str:
        """Render as Markdown with YAML frontmatter."""
        lines = ["---"]
        lines.append(f"source: {self.source}")
        lines.append(f"source_id: {self.source_id}")
        lines.append(f"url: {self.url}")
        lines.append(f"title: {_yaml_quote(self.title)}")
        if self.author:
            lines.append(f"author: {_yaml_quote(self.author)}")
        if self.date:
            lines.append(f"date: {self.date.isoformat()}")
        for _name, _s in self.signals.items():
            lines.append(f"signal {_name}: {_s.value} ({_s.kind})")
        if self.tags:
            lines.append("tags: [" + ", ".join(_yaml_quote(t) for t in self.tags) + "]")
        lines.append("---")
        lines.append("")
        lines.append(f"# {self.title}")
        lines.append("")
        lines.append(self.content)
        return "\n".join(lines)

    def to_summary(self) -> str:
        """One-line summary for list views."""
        parts = [f"[{self.source}]", self.title]
        if self.author:
            parts.append(f"— {self.author}")
        if self.date:
            parts.append(f"({self.date.date().isoformat()})")
        return " ".join(parts)

    def attention_value(self) -> Optional[float]:
        """Max value among ATTENTION-class signals (engagement + citation). The ranker engagement
        term and the recall index read this. None if no such
        signal. Mechanical (a max over named facts), not a judgment."""
        vals = [s.value for s in self.signals.values()
                if s.kind in _ATTENTION_KINDS and isinstance(s.value, (int, float))]
        return max(vals) if vals else None

    def to_tool_dict(self, *, full: bool = False, content_cap: int = 2000, debug: bool = False) -> dict:
        """Agent-facing serialization for the MCP omniseek_* tools — the single lean projection.

        DROPS internal metadata WEIGHT from the agent projection (it stays on the cached document,
        just isn't sent to the agent): ``metadata['raw']`` ALWAYS (the lossless escape-hatch is
        write-only — no code path consumes it — ~65% of a ranked payload), PLUS the ranking / recall
        TELEMETRY (``_META_TELEMETRY``: recall_rrf / freshness_class / relevance_hook / ...) unless
        ``debug=True``. That telemetry is read only inside the pipeline that BUILDS the result (never
        by a consumer of the returned doc), so dropping it is lossless to the agent (~25% of a ranked
        doc); the SIGNAL is kept — _rank, also_in, seen_before / first_seen_at, and source-native
        fields. Pass ``debug=True`` for the /eye-fix rank-analysis case (keeps the full telemetry).

        ``full=False`` (DISCOVERY — omniseek_search / omniseek_search_ranked, where the agent triages
        many results) caps ``content`` to a ``content_cap``-char preview and sets
        ``content_truncated`` + ``content_full_chars`` so the agent knows to drill in
        (``omniseek_add_url`` on this doc's ``url``) for the whole text. ``full=True`` (DRILL-DOWN —
        omniseek_fetch / omniseek_add_url, a source/URL the agent already chose) keeps content whole.
        """
        d = self.model_dump(mode="json")
        meta = d.get("metadata")
        if isinstance(meta, dict):
            drop = {"raw"} if debug else ({"raw"} | _META_TELEMETRY)
            if any(k in meta for k in drop):
                d["metadata"] = {k: v for k, v in meta.items() if k not in drop}
        if not full:
            content = d.get("content") or ""
            if len(content) > content_cap:
                d["content"] = content[:content_cap]
                d["content_truncated"] = True
                d["content_full_chars"] = len(content)
        return d


def jsonsafe(obj, _depth: int = 0):
    """Best-effort convert an arbitrary value to a JSON-serializable structure, for
    stashing a source's raw payload in ``metadata['raw']`` (the lossless escape hatch).

    Dicts/lists recurse; objects try ``model_dump``/``dict``/``_asdict``; datetimes →
    isoformat; anything else → ``str``. Depth-capped against pathological nesting.
    """
    if _depth > 6:
        return str(obj)
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, dict):
        return {str(k): jsonsafe(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [jsonsafe(v, _depth + 1) for v in obj]
    for attr in ("model_dump", "dict", "_asdict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return jsonsafe(fn(), _depth + 1)
            except Exception:  # noqa: BLE001
                break
    if hasattr(obj, "isoformat"):
        try:
            return obj.isoformat()
        except Exception:  # noqa: BLE001
            pass
    return str(obj)


def keyword_score_filter(docs: list[Document], query: str) -> list[Document]:
    """Filter + rank docs by lexical relevance to ``query`` (title weighted 3x over content).

    Delegates to ``omniseek.core.relevance`` (BM25-shaped: tf saturation + length
    normalization + CJK bigrams + ASCII word boundaries), which replaced raw
    term-counting after it measurably drowned true hits (term spam, long docs,
    CJK exact-substring only).

    Contract unchanged: an empty / term-less query returns ``docs`` as given, so
    the caller's own pre-sort order is preserved. With real terms, only docs
    matching at least one term come back, best first; no match means ``[]``, an
    honest "no match" rather than a silent fallback to the unfiltered list.
    """
    from omniseek.core.relevance import filter_rank  # local import: keep normalize dependency-free
    return filter_rank(docs, query)


async def akeyword_score_filter(docs: list[Document], query: str) -> list[Document]:
    """``keyword_score_filter`` for a caller on the event loop: the same result, the scoring through
    ``sources._base.aparse`` (on the loop when its measured rate says it is short, else in a worker of
    the process lane, sent only the (title, content) pairs). Called on the loop, the BM25 of a large
    holding stalls every other call of OmniSeek (cordis_eu, 3576 documents: 0.34 s of CPU per query,
    2026-12-08)."""
    from omniseek.core import relevance  # local imports: keep normalize dependency-free
    from omniseek.core.sources._base import aparse
    if not relevance.query_terms(query or ""):
        return docs
    pairs = [(d.title, d.content) for d in docs]
    order = await aparse(sum(len(t or "") + len(c or "") for t, c in pairs), relevance.filter_order, pairs, query)
    return [docs[i] for i in order]


def mk_signal(name: str, value, kind: str = 'engagement', by: str = '', unit: Optional[str] = None) -> dict:
    """Build a one-entry {name: Signal} map for an adapter to pass as signals=. by is the
    source-side provenance (e.g. reddit/score), stamped as computed_by=source:<by>. Coerces a
    numeric value to float, else None."""
    val = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    return {name: Signal(value=val, kind=kind, computed_by=('source:' + by if by else ''), unit=unit)}


# The keys each per-comment dict is guaranteed to carry in adapter output. Documents what
# EXISTS, not what might exist: 'ts' is deliberately EXCLUDED because the raw XHS comment
# API timestamp field name is unverified. A future builder who verifies it adds 'ts' then.
COMMENT_SCHEMA_KEYS = ('author', 'text', 'likes', 'id')


def _yaml_quote(s: str) -> str:
    """Quote a string for YAML if it contains special characters."""
    if any(c in s for c in ':#\n"\''):
        # Escape any inner double quotes and wrap
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s
