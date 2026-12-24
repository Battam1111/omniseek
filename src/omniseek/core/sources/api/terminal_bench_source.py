"""Terminal-Bench official leaderboards (Harbor Hub public read API, keyless).

MODE: STRUCTURE (each ranked row of the official board as its own document: agent, model, reasoning
effort, accuracy with its 95% CI, pass@k, trials, cost, tokens) + MONITOR (source_id = version and row
id, so a new submission surfaces as a new item).

Which page is the record (checked 2026-12-07):
- https://www.tbench.ai/leaderboard now redirects to the tbench.ai home page, which renders the
  Terminal-Bench 4.1 board from Harbor Hub data (the page embeds the same leaderboard id
  947c0b13-1d0f-43e0-bd7b-7e5d8c16187a, package terminal-bench/terminal-bench, description "The
  official leaderboard for Terminal-Bench 4.1."). Harbor's docs call tbench.ai "custom visuals backed by
  Hub" (https://docs.harborframework.com/harbor-hub/leaderboards, section "Display a leaderboard on your
  own website"). So the boards owned by the terminal-bench org on Harbor Hub are the record; tbench.ai
  and hub.harborframework.com both draw them.

Endpoint: ``POST https://api.harborframework.com/functions/v1/leaderboard-read`` with the JSON body
``{"package": "<org>/<dataset>", "name": "<board>", "page": n, "page_size": m}``; public boards need no
key. The answer is ``{leaderboard: {id, package, name, title, description, columns, rank_by, updated_at,
metadata_schema, metrics_schema, ...}, rows: [{id, rank, metadata, metrics, status, n_trials,
created_at, updated_at}], pagination: {total, page, page_size, total_pages}}``; a board that does not
exist answers 404 ``{"error": {"code": "not_found"}}``. page_size 500 was accepted (the 142 rows of 2.0
came in one page), so one board is one request.

The boards (``_BOARDS``) are listed here, read off each dataset's Hub page (the ``boards`` list it
renders): Harbor's list endpoint (``GET .../functions/v1/api/v1/leaderboards``) wants a
``Harbor-API-Version`` header and answered "Unsupported Harbor-API-Version: 2026-11-21" to the value the
Harbor CLI 0.28.0 itself sends, so it cannot be relied on. A new Terminal-Bench version means a new
board: add its row and move ``_DEFAULT`` (the version tbench.ai shows). The Hub page of a board is the
dataset version page with ``?tab=leaderboard&leaderboard=<name>`` (a board shows only on the dataset
versions it is associated with, so 4.0 is version 4 and 3.0 version 1 of terminal-bench); a single
row's own Hub address is in robots.txt's Disallow list, so a document links the board.

Row shapes differ by board: the 3.x / 4.x rows carry ``metadata.agent_display`` / ``model_display`` /
``agent_org`` / ``model_org`` as ``{url, label}`` links plus ``reasoning_effort``, and metrics
``accuracy`` (percent), ``accuracy_ci95_half_width``, ``pass_at_2..5``, ``n_trials``, ``successes``,
``total_cost_usd``, ``total_tokens``, ``avg_trial_duration_sec`` and the board's display strings; the
2.0 rows (imported from the old tbench.ai board) carry ``agent_name``, ``model_display`` as a plain
string, ``model_names``, ``agent_org`` / ``model_org`` as strings, ``verified``, and only accuracy with
its CI. A field a row does not carry is absent from the document, never filled in. Two rows can share
a rank (4.1 on 2026-12-07: two rows at rank 2).

Query grammar (what ``translate_filters`` writes; a caller may type it too): free words must all occur
in the row's agent / model / orgs / effort text; ``version:4.1|4.0`` or ``version:all`` picks boards
(default the current version); ``accuracy:60..`` bounds the accuracy in percent; ``date:2026-10-01..``
bounds the row's date; ``effort:max|xhigh``; ``model:<words>`` and ``agent:<words>`` (``+`` for a space)
match one column only. Rows come in board order (rank), newest version first.
"""

from __future__ import annotations

import functools
import logging
import re
from typing import Any, Optional

import anyio

from omniseek.core import _probe, cache, diag, http, portal
from omniseek.core.normalize import Document, mk_signal, to_utc
from omniseek.core.sources._base import SourceBase

logger = logging.getLogger(__name__)

API = "https://api.harborframework.com/functions/v1/leaderboard-read"
TIMEOUT = 30
PAGE_SIZE = 500
CACHE_TTL = 21600  # 6h: a board gains a few rows a week
_HUB = "https://hub.harborframework.com/orgs/terminal-bench/datasets"

# version -> (package, board name, Hub page of the board). Newest first.
_BOARDS: dict[str, tuple[str, str, str]] = {
    "4.1": ("terminal-bench/terminal-bench", "4-1-0", f"{_HUB}/terminal-bench/5?tab=leaderboard&leaderboard=4-1-0"),
    "4.0": ("terminal-bench/terminal-bench", "4-0-0", f"{_HUB}/terminal-bench/4?tab=leaderboard&leaderboard=4-0-0"),
    "3.0": ("terminal-bench/terminal-bench", "3-0-0", f"{_HUB}/terminal-bench/1?tab=leaderboard&leaderboard=3-0-0"),
    "2.1": ("terminal-bench/terminal-bench-2-1", "main", f"{_HUB}/terminal-bench-2-1?tab=leaderboard&leaderboard=main"),
    "2.0": ("terminal-bench/terminal-bench-2", "2-0", f"{_HUB}/terminal-bench-2?tab=leaderboard&leaderboard=2-0"),
}
_DEFAULT = "4.1"

_TOKEN_RE = re.compile(r"(?:^|\s)(version|accuracy|date|effort|model|agent):(\S+)", re.IGNORECASE)


class BoardUnavailable(RuntimeError):
    """A board could not be read; the message is what the API answered or why nothing came back."""

    def __init__(self, reason: str, status: Optional[int] = None) -> None:
        super().__init__(reason)
        self.status = status


def _split(query: str) -> tuple[list[str], dict]:
    preds: dict = {}
    for m in _TOKEN_RE.finditer(query or ""):
        preds[m.group(1).lower()] = m.group(2)
    rest = _TOKEN_RE.sub(" ", query or "")
    return [t for t in rest.lower().split() if t], preds


def _versions(preds: dict) -> list[str]:
    want = preds.get("version")
    if not want:
        return [_DEFAULT]
    if want.lower() == "all":
        return list(_BOARDS)
    picked = [v for v in want.split("|") if v in _BOARDS]
    return [v for v in _BOARDS if v in picked]


def _label(v: Any) -> str:
    if isinstance(v, dict):
        return str(v.get("label") or "").strip()
    return str(v).strip() if v is not None else ""


def _link(v: Any) -> Optional[str]:
    return (v.get("url") or None) if isinstance(v, dict) else None


def _model(md: dict) -> str:
    return _label(md.get("model_display")) or ", ".join(str(m) for m in (md.get("model_names") or []))


def _agent(md: dict) -> str:
    return _label(md.get("agent_display")) or str(md.get("agent_name") or "")


def _haystack(r: dict) -> str:
    md = r.get("metadata") or {}
    return " ".join([_agent(md), _model(md), _label(md.get("agent_org")), _label(md.get("model_org")),
                     str(md.get("reasoning_effort") or ""), str(md.get("agent_name") or ""),
                     " ".join(str(m) for m in (md.get("model_names") or []))]).lower()


def _keep(r: dict, preds: dict) -> bool:
    md = r.get("metadata") or {}
    mt = r.get("metrics") or {}
    if "accuracy" in preds:
        lo, _, hi = preds["accuracy"].partition("..")
        acc = mt.get("accuracy")
        if not isinstance(acc, (int, float)):
            return False
        if (lo and acc < float(lo)) or (hi and acc > float(hi)):
            return False
    if "date" in preds:
        lo, _, hi = preds["date"].partition("..")
        d = str(md.get("date") or "")[:10]
        if not d or (lo and d < lo) or (hi and d > hi):
            return False
    if "effort" in preds and str(md.get("reasoning_effort") or "").lower() not in {
            v.lower() for v in preds["effort"].split("|")}:
        return False
    for col, text in (("model", _model(md)), ("agent", _agent(md))):
        if col in preds and not all(w in text.lower() for w in preds[col].lower().split("+") if w):
            return False
    return True


class TerminalBenchAdapter(SourceBase):
    name = "terminal_bench"
    needs_credentials = False
    kind = "lookup"
    domains = ["eval", "models"]
    regions = ["global"]
    modes = ["STRUCTURE", "MONITOR"]
    explicit_only = ("Terminal-Bench leaderboard rows (Harbor Hub): a named lookup, "
                     "omniseek_search sources=['terminal_bench']")
    description = (
        "Terminal-Bench 官方榜单 (Harbor Hub 公开读接口, 免钥匙; tbench.ai 首页画的就是它): 每行一条, "
        "agent / 模型 / 推理档 / 准确率与 95% 置信半宽 / pass@2-5 / 试次 / 成本 / token / 日期. "
        "版本 4.1 (默认) / 4.0 / 3.0 / 2.1 / 2.0 (filters version, 或 'version:all'); "
        "关键词过滤 agent/模型/厂商 ('claude' / 'codex' / 'gpt'); 过滤 accuracy / date / effort / model / agent. "
        "空 query = 按榜单名次."
    )

    filters = {
        "version": {"type": "keyword", "ops": ["eq", "any"], "values": list(_BOARDS),
                    "doc_key": "metadata.version",
                    "desc": "Terminal-Bench version of the board (default 4.1, the one tbench.ai shows)"},
        "accuracy": {"type": "number", "ops": ["gte", "lte", "range"], "doc_key": "metadata.accuracy",
                     "desc": "accuracy in percent, as the board ranks it"},
        "date": {"type": "date", "ops": ["eq", "gte", "lte", "range"], "doc_key": "date",
                 "desc": "the row's date (Release Date column: when the submission was released)"},
        "effort": {"type": "keyword", "ops": ["eq", "any"], "doc_key": "metadata.reasoning_effort",
                   "desc": "reasoning effort as the board writes it (low / high / xhigh / max ...); 3.x and 4.x boards only"},
        "model": {"type": "text", "ops": ["text"], "doc_key": "metadata.model",
                  "desc": "words that must all occur in the Model column"},
        "agent": {"type": "text", "ops": ["text"], "doc_key": "metadata.agent",
                  "desc": "words that must all occur in the Agent column"},
    }
    coverage = {"since": None, "until": None,
                "gaps": ["only the five public boards of the terminal-bench org (2.0, 2.1, 3.0, 4.0, 4.1)"],
                "note": "the official Harbor Hub boards as they stand now; no history of past ranks"}
    samples = [{"query": ""}, {"query": "claude", "filters": {"version": ["4.1", "4.0"]}},
               {"query": "", "filters": {"version": "2.0", "accuracy": {"gte": 70}}}]
    as_of_field = "date"

    def translate_filters(self, query: str, clauses: list) -> str:
        from omniseek.core.filters import Unsupported
        toks = []
        for c in clauses:
            if c.field in ("version", "effort"):
                vals = [c.value] if c.op == "eq" else list(c.value)
                if any(" " in str(v) or "|" in str(v) for v in vals):
                    raise Unsupported(c.field, "a value with a space or | cannot be sent")
                toks.append(f"{c.field}:{'|'.join(str(v) for v in vals)}")
            elif c.field == "accuracy":
                toks.append(f"accuracy:{'' if c.lo is None else c.lo}..{'' if c.hi is None else c.hi}")
            elif c.field == "date":
                toks.append(f"date:{c.lo.isoformat() if c.lo else ''}..{c.hi.isoformat() if c.hi else ''}")
            elif c.field in ("model", "agent"):
                if "+" in str(c.value):
                    raise Unsupported(c.field, "a value with + cannot be sent")
                toks.append(f"{c.field}:{'+'.join(str(c.value).split())}")
            else:
                raise Unsupported(c.field)
        return " ".join([(query or "").strip(), *toks]).strip()

    async def _aboard(self, version: str, *, fresh: bool = False) -> dict:
        """One board, ``{"leaderboard": {...}, "rows": [...]}``: from the disk cache while it is warm,
        else every page from the API, cached for ``CACHE_TTL``. ``fresh`` skips the cache read (the
        health check) and still writes what it got. A failed read raises ``BoardUnavailable`` with
        what the API answered and caches nothing; a board missing pages would rank as if whole, so one
        failed page fails the read. In cache-only mode a cold cache is an empty board."""
        package, board, _page = _BOARDS[version]
        key = cache.make_key("terminal_bench", "board", package, board)
        if not fresh:
            cached = await cache.aget_once(key)
            if cached is not None:
                return cached
        if cache.cache_only():
            cache.not_kept(API)
            return {"leaderboard": {}, "rows": []}
        rows: list = []
        meta: dict = {}
        page = 1
        while True:
            with diag.tap() as seen:
                data = await http.apost_json(API, json={"package": package, "name": board, "page": page,
                                                        "page_size": PAGE_SIZE}, timeout=TIMEOUT)
            if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
                recs = [r for r in seen if isinstance(r, dict)]
                last = recs[-1] if recs else {}
                raise BoardUnavailable(
                    f"Terminal-Bench {version} ({package}/{board}): " + diag.failure_reason(
                        recs, fallback=f"the API answered no rows: {str(data)[:200]}"), last.get("status"))
            meta = data.get("leaderboard") or meta
            rows.extend(data["rows"])
            pg = data.get("pagination") or {}
            if page >= int(pg.get("total_pages") or 1):
                break
            page += 1
        lb = {k: meta.get(k) for k in ("id", "package", "name", "title", "description", "updated_at")}
        out = {"leaderboard": lb, "rows": [r for r in rows if r.get("status", "display") == "display"]}
        await anyio.to_thread.run_sync(
            functools.partial(cache.set, key, out, ttl=CACHE_TTL), limiter=portal.IO_LANE)
        return out

    async def asearch(self, query: str, limit: int = 10) -> list[Document]:
        terms, preds = _split(query)
        docs: list[Document] = []
        for version in _versions(preds):
            board = await self._aboard(version)
            total = len(board["rows"])
            for r in board["rows"]:
                if terms and not all(t in _haystack(r) for t in terms):
                    continue
                if preds and not _keep(r, preds):
                    continue
                docs.append(self._to_doc(version, board["leaderboard"], r, total))
        return docs[:limit]

    async def afetch_url(self, url: str) -> Optional[Document]:
        # A board page is a whole table, not one document; omniseek_search reads it row by row.
        return None

    async def ahealth_check(self) -> tuple[Optional[bool], str]:
        try:
            n = len((await self._aboard(_DEFAULT, fresh=True))["rows"])
        except BoardUnavailable as exc:
            if exc.status == 429 or _probe.says_rate_limited(str(exc)):
                return None, _probe.rate_limited("api.harborframework.com", status=exc.status or 429)
            return False, str(exc)
        if n:
            return True, f"OK (Terminal-Bench {_DEFAULT}: {n} rows)"
        return False, f"the Terminal-Bench {_DEFAULT} board answered with no rows"

    @staticmethod
    def _to_doc(version: str, lb: dict, r: dict, total: int) -> Document:
        md = r.get("metadata") or {}
        mt = r.get("metrics") or {}
        package, board, page_url = _BOARDS[version]
        agent, model = _agent(md), _model(md)
        effort = md.get("reasoning_effort")
        acc = mt.get("accuracy")
        ci = mt.get("accuracy_ci95_half_width")
        rank = r.get("rank")

        head = f"TB {version} #{rank} {model or '?'} · {agent or '?'}" + (f" ({effort})" if effort else "")
        # The board's own display string ("**65.8%** ± 2.8%"), so the title reads as the page does
        # (2.85 rounds to 2.8 there; a local format would print 2.9).
        shown = re.sub(r"[*_`]", "", str(mt.get("display_accuracy") or "")).strip()
        if shown:
            head += f" · {shown}"
        elif isinstance(acc, (int, float)):
            head += f" · {acc:.1f}%" + (f" ± {ci:.1f}" if isinstance(ci, (int, float)) else "")

        lines = [f"{lb.get('title') or 'Terminal-Bench ' + version} (official, Harbor Hub {package}/{board}): "
                 f"rank {rank} of {total}"]
        lines.append("Agent: " + agent + (f" ({_label(md.get('agent_org'))})" if md.get("agent_org") else "")
                     + (f", version {md['agent_version']}" if md.get("agent_version") else ""))
        lines.append("Model: " + model + (f" ({_label(md.get('model_org'))})" if md.get("model_org") else "")
                     + (f", reasoning effort {effort}" if effort else ""))
        if isinstance(acc, (int, float)):
            acc_line = f"Accuracy: {acc}%" + (f" ± {ci} (95% CI half width)" if ci is not None else "")
            if mt.get("successes") is not None and mt.get("n_trials") is not None:
                acc_line += f", {mt['successes']} of {mt['n_trials']} trials passed"
            lines.append(acc_line)
        passk = {k: mt[k] for k in ("pass_at_2", "pass_at_3", "pass_at_4", "pass_at_5") if mt.get(k) is not None}
        if passk:
            lines.append("  ".join(f"{k.replace('pass_at_', 'pass@')}={v}" for k, v in passk.items()))
        cost_bits = []
        if mt.get("total_cost_usd") is not None:
            cost_bits.append(f"cost ${mt['total_cost_usd']}")
        if mt.get("total_tokens") is not None:
            cost_bits.append(f"{mt['total_tokens']} tokens")
        if mt.get("avg_trial_duration_sec") is not None:
            cost_bits.append(f"{mt['avg_trial_duration_sec']} s per trial")
        if cost_bits:
            lines.append("Run: " + ", ".join(cost_bits))
        if md.get("verified") is not None:
            lines.append(f"Verified: {md['verified']}")
        if md.get("date"):
            lines.append(f"Date: {md['date']}")

        metadata = {
            "version": version, "board": f"{package}/{board}", "leaderboard_title": lb.get("title"),
            "leaderboard_id": lb.get("id"), "board_updated_at": lb.get("updated_at"), "row_id": r.get("id"),
            "rank": rank, "rows_on_board": total, "agent": agent, "agent_url": _link(md.get("agent_display")),
            "agent_org": _label(md.get("agent_org")) or None, "model": model,
            "model_url": _link(md.get("model_display")), "model_org": _label(md.get("model_org")) or None,
            "reasoning_effort": effort, "accuracy": acc, "accuracy_ci95_half_width": ci,
            "date": md.get("date"), "row_metadata": md, "metrics": mt,
            "attribution": "Terminal-Bench leaderboard on Harbor Hub (hub.harborframework.com)",
        }
        for k in ("n_trials", "successes", "pass_at_2", "pass_at_3", "pass_at_4", "pass_at_5",
                  "total_cost_usd", "total_tokens", "avg_trial_duration_sec", "verified"):
            v = mt.get(k, md.get(k))
            if v is not None:
                metadata[k] = v

        return Document(
            source="terminal_bench",
            source_id=f"{version}:{r.get('id')}",
            url=page_url,
            title=head,
            content="\n".join(lines),
            author=_label(md.get("model_org")) or None,
            date=to_utc(md.get("date")),
            signals=mk_signal("accuracy", acc, kind="other", by="harbor_hub/metrics.accuracy", unit="percent"),
            tags=["leaderboard", "eval", "terminal-bench", f"tb-{version}"],
            metadata={k: v for k, v in metadata.items() if v is not None},
        )


from omniseek.core.fetcher import register_adapter

register_adapter(TerminalBenchAdapter())
