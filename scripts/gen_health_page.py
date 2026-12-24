"""The page "Which sources answer today", from one JSON document of `omniseek doctor --sources --json`."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Optional


# What the document says, and what a reader is told.
STATUSES = {
    "up": "answers",
    "degraded": "answers in part",
    "blocked": "refuses this machine",
    "rate_limited": "too many requests",
    "down": "no answer",
    "skipped": "not asked",
}
NAMED, NEEDS_KEY, OUT_OF_TIME = "explicit-only", "requires operator credentials", "sweep budget exhausted"
NOT_ASKED = {
    NAMED: "read only when you name it",
    NEEDS_KEY: "needs a key, which the checking machine does not have",
    OUT_OF_TIME: "not reached in the time this run had",
}
ACCESS = {"free": "free", "keyed": "needs a key", "walled": "needs your login"}

INTRO = """\
Once a week a GitHub machine asks each of OmniSeek's sources one small question. This is what came back. One
question a week is a sign of life, not a promise.

Some sites refuse GitHub's machines and answer a home computer, so yours usually reaches more.
`omniseek doctor --sources` asks the same questions from where you are."""


def _number(value: object, label: str) -> int | float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a JSON number")
    return value


def _count(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{label} must be a non-negative JSON integer")
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a JSON string")
    return value


def _markdown(value: object) -> str:
    return (
        str(value)
        .replace("\N{EM DASH}", "-")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("|", "\\|")
    )


def _validate(payload: dict) -> None:
    if not isinstance(payload, dict):
        raise ValueError("the document must be a JSON object")
    for field in ("generated_utc", "vantage", "omniseek_version"):
        _text(payload.get(field), field)
    _number(payload.get("sweep_seconds"), "sweep_seconds")

    sources = payload.get("sources")
    if not isinstance(sources, list):
        raise ValueError("sources must be a JSON array")
    seen: set[str] = set()
    for index, row in enumerate(sources):
        if not isinstance(row, dict):
            raise ValueError(f"sources[{index}] must be an object")
        for field in ("name", "domain", "tier", "status", "detail"):
            _text(row.get(field), f"sources[{index}].{field}")
        if row["name"] in seen:
            raise ValueError(f"duplicate source name: {row['name']}")
        seen.add(row["name"])
        if row["status"] not in STATUSES:
            raise ValueError(f"unknown source status: {row['status']}")
        if row.get("latency_ms") is not None:
            _number(row["latency_ms"], f"sources[{index}].latency_ms")
            if row["status"] == "skipped":
                raise ValueError("skipped sources must have null latency_ms")

    summary = payload.get("summary")
    if not isinstance(summary, dict):
        raise ValueError("summary must be a JSON object")
    why = Counter(row["detail"] for row in sources if row["status"] == "skipped")
    expected = {status: sum(row["status"] == status for row in sources) for status in STATUSES}
    expected["skipped_policy"] = why[NAMED] + why[NEEDS_KEY]
    expected["skipped_budget"] = why[OUT_OF_TIME]
    expected["skipped_capability"] = expected["skipped"] - expected["skipped_policy"] - expected["skipped_budget"]
    expected["total"] = len(sources)
    for field, count in expected.items():
        if _count(summary.get(field), f"summary.{field}") != count:
            raise ValueError(f"summary.{field} does not match sources")


def render_page(payload: dict) -> str:
    _validate(payload)
    rows = payload["sources"]
    asked = [row for row in rows if row["status"] != "skipped"]
    count = Counter(row["status"] for row in rows)
    why = Counter(NOT_ASKED.get(row["detail"], "for a reason of its own") for row in rows if row["status"] == "skipped")
    answered = count["up"] + count["degraded"]
    lines = [
        "# Which sources answer today",
        "",
        INTRO,
        "",
        f"Checked {_markdown(payload['generated_utc'])} from {_markdown(payload['vantage'])}, with OmniSeek "
        f"{_markdown(payload['omniseek_version'])}, in {payload['sweep_seconds']:.0f} seconds.",
        "",
        f"**{answered} of the {len(asked)} sources asked answered.**",
        "",
        "| Result | Sources |",
        "| --- | --- |",
    ]
    lines += [f"| {word} | {count[status]} |" for status, word in STATUSES.items() if status != "skipped"]
    lines += [f"| not asked: {reason} | {n} |" for reason, n in why.most_common()]
    lines.append("")

    by_domain: dict[str, list[dict]] = {}
    for row in rows:
        by_domain.setdefault(row["domain"], []).append(row)
    for domain in sorted(by_domain):
        lines += [f"## {_markdown(domain)}", "", "| Source | Access | Result | Took | Why |", "| --- | --- | --- | --- | --- |"]
        for row in sorted(by_domain[domain], key=lambda item: item["name"]):
            took = "" if row["latency_ms"] is None else f"{row['latency_ms'] / 1000:.1f} s"
            reason = "" if row["status"] == "up" else NOT_ASKED.get(row["detail"], row["detail"])
            lines.append(f"| {_markdown(row['name'])} | {_markdown(ACCESS.get(row['tier'], row['tier']))} | "
                         f"{STATUSES[row['status']]} | {took} | {_markdown(reason)} |")
        lines.append("")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sweep_json")
    parser.add_argument("--out", default="README.md")
    args = parser.parse_args(argv)
    page = render_page(json.loads(Path(args.sweep_json).read_text(encoding="utf-8")))
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8", newline="\n")
    print(f"wrote {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
