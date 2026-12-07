"""Relaxing a short keyword AND match, shared by the keyword-only paper upstreams (dblp, arXiv).

Why (2026-10-18): a person writes a sentence ("threshold verifiable random function
post-quantum lattice"); an upstream that only matches keywords reads it by its own rule. dblp's title
text index wants EVERY word in the title, so a long sentence almost always matches nothing; arXiv
joined the bare words with OR and ranked physics papers on "lattice" first. Both adapters send the
words ANDed, and when that match comes back short they ask the word sets this module builds.

THE ORDER COMES FROM THE LOCAL RECALL INDEX (2026-12-02): how many of its documents hold each word
(``recall.store.doc_counts``, read on this machine in about 10 ms for eight words). Each upstream used to
be asked: arXiv has no call counting several words, so a seven-word sentence cost seven requests 3 s
apart (27 to 46 s measured, two to five papers back), and dblp one more request 10 s after the first.

THE WORD SETS GO OUT IN ONE REQUEST (each request waits out the upstream's own gate: dblp's 10 s
Crawl-delay, arXiv's 3 s), ``plan_sets``:

1. the chain that drops the most common word, then the next, down to the two rarest;
2. arXiv (whole abstracts, so a record may hold most of the sentence): every set that leaves one word out;
3. dblp (titles, which rarely hold more than two or three of its words): every pair among the five rarest;
4. when the index holds some of the words and not the others, the same chain over the known ones: a
   word no document holds may be a typo, and any AND that keeps it is empty; it may as well be the
   paper's own new name, so the rest keep it as the rarest.

What comes back is ranked by how much of the sentence a record holds, a rare word counting for more
(arXiv: ``Plan.coverage``; dblp: its BM25 over the titles). Compared on five sentences for arXiv
(2026-12-02) with the plan it replaced, which took one word set and dropped the rest: the same papers for
two, more and closer ones for three ("reward hacking detection code generation unit tests reinforcement
learning" now finds the reward-hacking detection papers first).

PROVISIONAL NUMBER: ``MIN_HITS`` (measured 2026-10-18, with a calibration plan).
``MIN_WORDS`` is not a tunable: a result is on topic when it holds at least two of the query's content
words, so a one-word match cannot be on topic by that rule.
"""

from __future__ import annotations

import functools
import itertools
import math
from dataclasses import dataclass, field
from typing import Optional

import anyio

from omniseek.core import portal, relevance

# Stop at the full sentence once it returns at least this many records (capped by the caller's limit).
MIN_HITS = 3
# Never relax below two words (see the module docstring: derived, not tuned).
MIN_WORDS = 2
# More words only narrow an AND match further; past this the query is long and the match tiny.
MAX_WORDS = 8

# English function words that carry no title signal (arXiv even treats ``all:the`` as a filter that
# matches 9k records, so ANDing one in would cut the match instead of being ignored).
STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into", "is", "it",
    "its", "of", "on", "or", "the", "their", "this", "that", "to", "via", "was", "were", "with",
})


def answerable_terms(terms: list) -> list:
    """The terms an upstream holding English text can match: dblp's titles and arXiv's titles and
    abstracts are English, so a Chinese, Japanese or Korean term matches nothing there (6 of dblp's 7.6 M
    titles hold a word starting with 研究, 2026-12-02) and is left out. [] when that leaves fewer than
    ``MIN_WORDS`` of a query that had such terms: one leftover English word is not the query's topic."""
    kept = [t for t in terms if not relevance.has_continua(t)]
    return kept if len(kept) == len(terms) or len(kept) >= MIN_WORDS else []


@dataclass
class Plan:
    """The relaxed word sets of a sentence, tightest first, and what each word weighs."""
    sets: list = field(default_factory=list)
    weight: dict = field(default_factory=dict)

    def coverage(self, held) -> float:
        """How much of the sentence a record holding the words ``held`` covers (a rare word weighs more)."""
        return sum(self.weight.get(w, 0.0) for w in held)


def _chain(words: list, counts: dict) -> list:
    """``words`` without the most common one, then without the two most common, down to ``MIN_WORDS``.
    With no counts the shortest words go first; ties keep the query's order."""
    pos = {w: i for i, w in enumerate(words)}
    out, cur = [], list(words)
    for w in sorted(words, key=lambda x: (-counts.get(x, 0), len(x), pos[x])):
        cur = [x for x in cur if x != w]
        if len(cur) < MIN_WORDS:
            break
        out.append(list(cur))
    return out


def plan_sets(words: list, counts: dict, *, leave_one_out: bool = False, pairs_among: int = 0,
              longest: Optional[int] = None) -> list:
    """The relaxed word sets (module docstring), tightest first, each once, none shorter than
    ``MIN_WORDS``, none the full sentence, none of more than ``longest`` words. [] for a sentence of
    ``MIN_WORDS`` words or fewer."""
    if len(words) <= MIN_WORDS:
        return []
    sets = [[x for x in words if x != w] for w in words] if leave_one_out else []
    sets += _chain(words, counts)
    known = [w for w in words if counts.get(w)]
    if MIN_WORDS <= len(known) < len(words):
        sets += [known] + _chain(known, counts)
    rarest = set(sorted(words, key=lambda w: counts.get(w, 0))[:pairs_among])
    sets += [list(p) for p in itertools.combinations([w for w in words if w in rarest], 2)]
    uniq: list = []
    for s in sorted(sets, key=lambda x: -len(x)):
        if s not in uniq and (longest is None or len(s) <= longest):
            uniq.append(s)
    return uniq


def make_plan(words: list, counts: dict, **how) -> Plan:
    n = max(counts.values(), default=0) + 1
    return Plan(plan_sets(words, counts, **how),
                {w: math.log(1 + n / (1 + counts.get(w, 0))) for w in words})


async def aplan(words: list, **how) -> Plan:
    """``make_plan`` (``how``: ``plan_sets``) over the index's counts (read off the event loop)."""
    from omniseek.core.recall import store  # local import: the recall package imports the fetcher
    counts = await anyio.to_thread.run_sync(functools.partial(store.doc_counts, list(words)),
                                            limiter=portal.IO_LANE)
    return make_plan(words, counts, **how)


def tried_text(sets: list) -> str:
    """The word sets sent, for a diagnostic: ``a b c | a b``."""
    return " | ".join(" ".join(ws) for ws in sets)
