"""Which tools one server process lists.

A client that puts every tool's schema into every turn pays for all of them whether or not they are used:
the eighteen schemas are about 40,000 characters (2026-12-24), and an ordinary session calls two. So a
process can list fewer: ``--toolset core`` on the command line, or OMNISEEK_TOOLSET. Unset is ``full``, the
whole surface, so an install that never names a set keeps the tools it has.

A smaller set hides schemas, not abilities. Every read-only tool left out still runs through omniseek_gather,
and omniseek_sources names what each one does. The tools that write are not batchable, so they need a set that
lists them: the sensor is in every set, the rulings, the statements and the curator only in the full one.

This module imports nothing of the engine: the command line reads the names before the engine loads.
"""
from __future__ import annotations

import os

ENV = "OMNISEEK_TOOLSET"
DEFAULT = "full"

# The sensor is in core because it writes: gather cannot run it, and "watch this and tell me what is new" is an
# everyday request.
CORE = ("omniseek_search", "omniseek_read", "omniseek_view", "omniseek_transcribe", "omniseek_sources", "omniseek_gather", "omniseek_sensor")
RESEARCH = CORE + ("omniseek_field_skeleton", "omniseek_paper_recommend", "omniseek_paper_enrich", "omniseek_resolve_identity",
                   "omniseek_coauthors", "omniseek_institution_cohort", "omniseek_graph")
SETS = {"core": CORE, "research": RESEARCH, "full": None}   # None: every registered tool


def chosen() -> "tuple[str, str]":
    """(the set this process lists, a complaint or ""). A name nobody defined lists everything: a typing
    error in a config file must not take tools away without saying so."""
    name = (os.environ.get(ENV) or "").strip().lower()
    if not name:
        return DEFAULT, ""
    if name in SETS:
        return name, ""
    return DEFAULT, f"{ENV}={name!r} is not one of {', '.join(SETS)}; listing every tool"


def left_out(name: str, registered: "list[str]") -> "list[str]":
    """The registered tools the set ``name`` does not list, in registration order."""
    keep = SETS[name]
    return [] if keep is None else [t for t in registered if t not in keep]


def note(name: str, hidden: "list[str]", batchable) -> str:
    """What the server's instructions (and omniseek_sources) say about the tools it does not list."""
    if not hidden:
        return ""
    through = [t for t in hidden if t in batchable]
    need = [t for t in hidden if t not in batchable]
    text = f"This server lists its {name} tools only."
    if through:
        text += (f" These run through omniseek_gather(calls=[{{\"tool\": \"{through[0]}\", \"args\": {{...}}}}]): "
                 f"{', '.join(through)}; omniseek_sources() says what each does.")
    if need:
        text += (f" Not available in this set: {', '.join(need)}. To list them, the user runs "
                 f"`omniseek setup --toolset full` and restarts the app.")
    return text
