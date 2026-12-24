"""``omniseek doctor --sources``: ask every source, one by one, whether it answers from this computer.

One probe per source, the adapter's own ``health_check``. It says what this vantage reaches today; it promises
nothing about tomorrow. A source that answers nothing without its key is not asked while the key is not here,
and one that is read only when named is not asked unless its own file says that somebody set it up.

``--json`` prints one document. The project's weekly page is made from it, and the page's generator checks the
document, so its keys, the statuses and the three ``*_DETAIL`` texts are a contract.
"""
from __future__ import annotations

import json
import re
import sys
import time

USAGE = """\
usage: omniseek doctor --sources [--only a,b] [--limit N] [--budget SECONDS] [--json] [--vantage TEXT]

Asks every source whether it answers from this computer. A whole run takes about half a minute.

  --only a,b        these sources only
  --limit N         the first N by name
  --budget SECONDS  stop after this long; what was not reached reads "skipped" (default 900)
  --json            one JSON document instead of the list
  --vantage TEXT    where this ran, a word for the JSON document (default "local")"""

STATUSES = ("up", "degraded", "rate_limited", "blocked", "down", "skipped")
KEY_DETAIL = "requires operator credentials"
NAMED_DETAIL = "explicit-only"
BUDGET_DETAIL = "sweep budget exhausted"

_LIMITED = re.compile(r"\b429\b|rate[\s_-]*limit|throttl(?:e|ed|ing)|too many requests|budget is used up",
                      re.IGNORECASE)
_REFUSED = re.compile(r"\b(?:401|403)\b|\bbot check\b")


def _status(healthy: "bool | None", said: str, finished: bool) -> str:
    """The published status of one probe. A probe that never came back is ``down`` from here; None from one
    that did means the source was not asked (a scarce quota, a gate of our own) unless it names a limit."""
    if not finished:
        return "down"
    if healthy is not True and _REFUSED.search(said):
        return "blocked"
    if _LIMITED.search(said):
        return "rate_limited"
    if healthy is None:
        return "skipped"
    if healthy:
        return "degraded" if "degraded" in said.lower() else "up"
    return "down"


def _row(entry: dict, status: str, detail: str = "", took_s: "float | None" = None) -> dict:
    return {"name": entry["name"], "domain": (entry.get("domains") or ["general"])[0],
            "tier": entry.get("access_tier", "free"), "status": status,
            "latency_ms": None if status == "skipped" or took_s is None else round(took_s * 1000),
            "detail": "" if status == "up" else detail[:200]}


async def _sweep(entries: "list[dict]", budget_s: float) -> "list[dict]":
    """One row per entry, in the order given."""
    import anyio

    from omniseek.core import auth, fetcher, portal

    portal.bind()
    until = time.monotonic() + budget_s
    slots = anyio.CapacityLimiter(fetcher._HEALTH_WORKERS)
    rows = {entry["name"]: _row(entry, "skipped", BUDGET_DETAIL) for entry in entries}
    asked = 0

    async def ask(entry: dict) -> None:
        nonlocal asked
        name = entry["name"]
        adapter = fetcher.get_adapter(name)
        async with slots:
            began = time.monotonic()
            left = until - began
            if left <= 0:
                return
            cap = float(getattr(adapter, "health_timeout_s", None) or fetcher._HEALTH_TIMEOUT_S)
            healthy, said, finished = await fetcher.ahealth_check_outcome(adapter, min(cap, left))
        if not finished and left < cap:
            return   # it was the budget that ran out, not the source
        said = " ".join(str(said or "").split())
        rows[name] = _row(entry, _status(healthy, said, finished), said, time.monotonic() - began)
        asked += 1
        if asked % 25 == 0:
            print(f"  {asked} asked ...", file=sys.stderr, flush=True)

    async with anyio.create_task_group() as group:
        for entry in entries:
            own_file = getattr(fetcher.get_adapter(entry["name"]), "key_file", None) or entry["name"]
            if entry.get("no_key"):
                rows[entry["name"]] = _row(entry, "skipped", KEY_DETAIL)
            elif entry.get("explicit_only") and not auth.is_configured(own_file):
                rows[entry["name"]] = _row(entry, "skipped", NAMED_DETAIL)
            else:
                group.start_soon(ask, entry)
    return [rows[entry["name"]] for entry in entries]


def _summary(rows: "list[dict]") -> dict:
    count = {status: sum(row["status"] == status for row in rows) for status in STATUSES}
    why = [row["detail"] for row in rows if row["status"] == "skipped"]
    policy, budget = sum(d in (KEY_DETAIL, NAMED_DETAIL) for d in why), why.count(BUDGET_DETAIL)
    return {**count, "skipped_policy": policy, "skipped_capability": len(why) - policy - budget,
            "skipped_budget": budget, "total": len(rows)}


def _print_list(rows: "list[dict]", summary: dict, took_s: float) -> None:
    from textwrap import shorten

    for status in ("down", "blocked", "rate_limited", "degraded"):
        for row in rows:
            if row["status"] == status:
                print(f"{status.replace('_', ' '):<13}{row['name']:<28}"
                      f"{shorten(row['detail'], 140, placeholder=' ...')}")
    print(f"\n{summary['up']} of the {summary['total'] - summary['skipped']} sources asked answer from here "
          f"({took_s:.0f} s).")
    for detail, meaning, how in (
            (KEY_DETAIL, "need a key that is not here", "  `omniseek key` says where to get each one, and saves it"),
            (NAMED_DETAIL, "are read only when named", ""),
            (BUDGET_DETAIL, "were not reached in the time given (--budget)", "")):
        names = [row["name"] for row in rows if row["status"] == "skipped" and row["detail"] == detail]
        if names:
            print(f"{len(names)} {meaning}: {', '.join(names)}" + (f"\n{how}" if how else ""))
    if summary["skipped_capability"]:
        print("Not asked, for a reason of their own:")
        for row in rows:
            if row["status"] == "skipped" and row["detail"] not in (KEY_DETAIL, NAMED_DETAIL, BUDGET_DETAIL):
                print(f"  {row['name']:<28}{shorten(row['detail'], 140, placeholder=' ...')}")


def _options(argv: "list[str]") -> "tuple[dict, str]":
    """(the options, a complaint or "")."""
    found = {"only": "", "limit": "", "budget": "900", "vantage": "local", "json": False}
    i = 0
    while i < len(argv):
        name, given, value = argv[i].partition("=")
        name = name.removeprefix("--")
        if name == "json" and argv[i].startswith("--"):
            found["json"] = True
        elif name in found and argv[i].startswith("--"):
            if not given:
                i += 1
                value = argv[i] if i < len(argv) else ""
            if not value:
                return found, f"--{name} needs a value"
            found[name] = value
        else:
            return found, f"omniseek doctor --sources does not know {argv[i]!r}"
        i += 1
    try:
        found["limit"] = int(found["limit"]) if found["limit"] else None
        found["budget"] = float(found["budget"])
    except ValueError:
        return found, "--limit and --budget take a number"
    return found, ""


def main(argv: "list[str]") -> int:
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return 0
    options, wrong = _options(argv)
    if wrong:
        print(f"{wrong}\n\n{USAGE}", file=sys.stderr)
        return 2

    import logging
    logging.disable(logging.CRITICAL)   # the rows say what went wrong, one line each
    import anyio

    from omniseek import __version__
    from omniseek import server  # noqa: F401: loads and registers every source
    from omniseek.core import fetcher

    entries = sorted((e for e in fetcher.list_sources(verbose=True) if not e.get("retired")), key=lambda e: e["name"])
    if options["only"]:
        wanted = {name.strip() for name in options["only"].split(",") if name.strip()}
        unknown = sorted(wanted - {e["name"] for e in entries})
        if unknown:
            print(f"no source is called {', '.join(unknown)}", file=sys.stderr)
            return 2
        entries = [e for e in entries if e["name"] in wanted]
    entries = entries[:options["limit"]]
    print(f"Asking {len(entries)} sources, {fetcher._HEALTH_WORKERS} at a time ...", file=sys.stderr, flush=True)
    began = time.monotonic()
    rows = anyio.run(_sweep, entries, options["budget"])
    took_s = time.monotonic() - began
    summary = _summary(rows)
    if options["json"]:
        print(json.dumps({"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                          "vantage": options["vantage"], "omniseek_version": __version__,
                          "sweep_seconds": round(took_s, 3), "sources": rows, "summary": summary}, indent=2))
    else:
        _print_list(rows, summary, took_s)
    return 0
