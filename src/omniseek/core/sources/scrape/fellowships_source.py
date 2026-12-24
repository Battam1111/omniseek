"""Fellowships — overseas PhD / postdoc funding (international-open awards).

Phase 4 (2026-05-29). The funding/fellowship dimension was a total blind
spot. A research pass (40+ calls) mapped the landscape, verifying which awards
are **open to international applicants** (many are citizens-only → excluded)
and which are feed-trackable.

Two layers:
1. **RSS bundle** (Batch A — feeds verified healthy on the host machine): institutional
   blogs that announce calls. Keyword-filtered to funding posts so we don't drown
   in general research news. Vector / CIFAR / IVADO / AI Singapore / Schmidt are
   dedicated; Google Research / Apple ML / NVIDIA blogs are where the big
   industry PhD Fellowships are announced (also in `frontier_labs`, but here we
   surface only the funding-relevant subset).
2. **Static reference links** (Batch C): awards with NO trackable feed (rolling /
   nomination-based / SPA portals). Listed with international-openness + window so
   the deployer can check timing manually. (Batch B — HTML-scraping NSERC/SINGA/NRF
   deadlines — is a future refinement; deadlines are annually stable.)

Key corrections from the recon (don't re-add these):
- **Banting & Vanier are DISCONTINUED** — replaced by NSERC CGRS-Doctoral / CPRA.
- **A*STAR AIF / CDF** are citizens/PR-only or internal → NOT open to applicants from abroad.
- Mitacs Globalink = undergrad only; Marie Curie = Europe-bound. Excluded.
"""

from __future__ import annotations

import re

from omniseek.core import portal
from omniseek.core.normalize import Document, jsonsafe, keyword_score_filter
from omniseek.core.sources.scrape._rss import RSSAdapterBase

# Funding-relevance keyword gate (applied to RSS entries).
_KW = re.compile(
    r"fellow|scholar|phd|ph\.d|postdoc|post-doc|grant|award|call for|nomination|funding|stipend",
    re.IGNORECASE,
)

# Batch C — awards with no trackable feed. (name, url, note: international-openness + window)
LINKS: list[tuple[str, str, str]] = [
    # PhD fellowships of industrial AI labs, most of them open worldwide
    ("Microsoft Research PhD Fellowship", "https://www.microsoft.com/en-us/research/academic-program/microsoft-research-fellowship/", "international, Hong Kong named; closes around December; tuition plus $17K"),
    ("Meta PhD Research Fellowship", "https://metaresearchphdfellowship.smapply.io/", "worldwide, any nationality; opens in August, closes in September"),
    ("Qualcomm Innovation Fellowship", "https://www.qualcomm.com/research/university-relations/innovation-fellowship", "has an APAC region; closes around April; $40K"),
    # Singapore
    ("NRF Fellowship (Singapore)", "https://www.nrf.gov.sg/grants/nrf-fellowship", "any nationality, within 7 years of the PhD; to start as an independent PI in Singapore"),
    ("NUS Presidential Postdoctoral Fellowship", "https://www.nus.edu.sg/careers/nus-programmes/", "worldwide, within a year of the PhD; open all year"),
    ("A*STAR SINGA (Singapore PhD)", "https://www.a-star.edu.sg/Scholarships/for-graduate-studies/singapore-international-graduate-award-singa", "for international PhD students; closes around 1 December"),
    ("Lee Kuan Yew Postdoctoral Fellowship (NTU)", "https://www.ntu.edu.sg/research/research-careers", "engineering, science, medicine; closes around January"),
    # Canada
    ("NSERC CGS-D / CGRS-Doctoral (Canada)", "https://www.nserc-crsng.canada.ca/Students-Etudiants/PG-CS/CGSD-BESCD_eng.asp", "for students at a Canadian university; closes around 17 October (replaces Vanier, discontinued)"),
    ("Canada Postdoctoral Research Award (CPRA)", "https://www.nserc-crsng.canada.ca/", "at most 20% go to international applicants, held in Canada (replaces Banting, discontinued)"),
    # AI and AI safety, held anywhere (independent and early-career researchers)
    ("Cooperative AI PhD Fellowship", "https://www.cooperativeai.com/phd-fellowship", "any nationality, any place; $40K a year for 3 years; closes around 16 November"),
    ("Open Philanthropy — early-career / AI safety", "https://www.openphilanthropy.org/how-to-apply-for-funding/", "any country; open all year"),
    ("EA Long-Term Future Fund (LTFF)", "https://funds.effectivealtruism.org/funds/far-future", "individuals and PhD students; open all year; median around $25K"),
    ("Branco Weiss Fellowship (ETH Zürich)", "https://brancoweissfellowship.org/", "any nationality, within 5 years of the PhD; closes around 15 January"),
    ("Foresight AI-Safety / AI-for-Science grants", "https://foresight.org/grants/grants-ai-for-science-safety/", "decided at the end of each month; $10K to $100K"),
    ("Manifund (AI-safety regranting)", "https://manifund.org/about/open-call", "open call; $5K to $50K"),
]


class FellowshipsAdapter(RSSAdapterBase):
    name = "fellowships"
    description = (
        "海外 PhD/postdoc 资助与 Fellowship：Vector/CIFAR/IVADO(加) + AISG/NRF/"
        "SINGA(新) + Google/Apple/NVIDIA/Meta/MS PhD Fellowship + Schmidt/OpenPhil/"
        "LTFF(全球 AI). 以对国际申请人开放的为主; RSS 自动 + 静态链接人工核窗口"
    )
    cache_ttl = 21600  # 6h
    feeds = [
        # 专用 fellowship/机构 feed（高信噪比）
        "https://vectorinstitute.ai/wp-json/wp/v2/posts?per_page=30&_fields=id,guid,date_gmt,link,title,excerpt",
        "https://cifar.ca/feed/",
        "https://ivado.ca/en/feed/",
        "https://aisingapore.org/feed/",
        "https://schmidtsciencefellows.org/feed/",
        # 工业实验室 blog（PhD Fellowship 在此公告；关键词过滤后仅留资助相关）
        "https://research.google/blog/rss/",
        "https://machinelearning.apple.com/rss.xml",
        "https://blogs.nvidia.com/feed/",
    ]

    def _static_docs(self) -> list[Document]:
        return [
            Document(
                source=self.name,
                source_id=url,
                url=url,
                title=name,
                content=f"{name}: {note} (资助 奖学金)",   # a question asked in Chinese finds it by these words
                tags=["fellowship", "manual-track"],
                metadata={
                    "manual_track": True,
                    "note": note,
                    "raw": jsonsafe({"name": name, "url": url, "note": note}),
                },
            )
            for name, url, note in LINKS
        ]

    async def asearch(self, query: str, limit: int = 10) -> list[Document]:
        """The bundle (feeds as coroutines, the parse and BM25 in the process lane), then the curated
        static shelf picked in, also in the process lane (two more BM25 passes)."""
        bundle = await super().asearch(query, max(limit * 4, 40))
        return await portal.run_cpu(_pick, bundle, self._static_docs(), query, limit)


def _pick(bundle: list[Document], static: list[Document], query: str, limit: int) -> list[Document]:
    """search's selection over the RSS bundle's hits and the curated shelf (pure CPU)."""
    # RSS entries, keyword-gated to funding-relevant posts.
    rss = [
        d for d in bundle
        if _KW.search((d.title or "") + " " + (d.content or ""))
    ]
    if not query:
        # No query: most-recent funding posts first, then the reference shelf.
        return (rss + static)[:limit]
    # Rank the curated award shelf and the live RSS announcements SEPARATELY,
    # then interleave (curated first). Otherwise terse fellowship entries get
    # buried under verbose institutional news on raw keyword counts.
    sr = keyword_score_filter(static, query)
    rr = keyword_score_filter(rss, query)
    out: list[Document] = []
    si = ri = 0
    while len(out) < limit and (si < len(sr) or ri < len(rr)):
        if si < len(sr):
            out.append(sr[si])
            si += 1
        if ri < len(rr) and len(out) < limit:
            out.append(rr[ri])
            ri += 1
    return out[:limit]


from omniseek.core.fetcher import register_adapter

register_adapter(FellowshipsAdapter())
