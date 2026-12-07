"""One arXiv record by id through arXiv's OAI-PMH interface (2026-12-02).

arXiv's legacy search API (``export.arxiv.org/api/query``) has answered HTTP 403 at arXiv's CDN edge
since 2026-12-02 between 21:11 and 00:53 UTC, to every vantage point tried (OmniSeek's exits, 14
check-host.net nodes in Europe, Asia and the US), while the root of the same host, /pdf/, /html/ and
/abs/ kept answering 200 and arXiv published no notice. OAI-PMH is the other machine interface arXiv
names in its API terms (info.arxiv.org/help/api/tou.html, the same "one request every three seconds,
a single connection at a time"), and it still answers, so a lookup by id reads it:
``GetRecord`` with ``metadataPrefix=arXivRaw`` on ``oaipmh.arxiv.org/oai``.

arXivRaw rather than the ``arXiv`` format: arXivRaw lists every version with its date, so the first
version's date (the API's ``published``) and the last one's (``updated``) are exact; the ``arXiv``
format's ``created`` is not the first version's date for every paper (1706.03762 reads 2023-08-02).
arXivRaw writes the authors as one string with TeX accents (``Sch\\"olkopf``), turned into names here.

``parse_record`` returns the entry in the shape feedparser gives an Atom API entry (id, title, summary,
authors, tags, arxiv_primary_category, arxiv_comment, arxiv_doi, arxiv_journal_ref, links,
published_parsed, updated_parsed), so ArxivAdapter._entry_to_document and enrich's withdrawal check read
it unchanged. OAI-PMH keeps the latest version only: a versioned id (2501.12948v1) is looked up as its
paper, and the record is the latest version's.

This module holds no adapter and sends nothing: arxiv_source sends the request through the arXiv gate
(upstreams.json "arxiv", whose hosts include oaipmh.arxiv.org). The file name does not end in
``_source``, so the auto-discovery walk skips it.
"""

from __future__ import annotations

import re
import unicodedata
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from typing import Optional

ENDPOINT = "https://oaipmh.arxiv.org/oai"
_OAI = "{http://www.openarchives.org/OAI/2.0/}"
_RAW = "{http://arxiv.org/OAI/arXivRaw/}"
_VERSION_RE = re.compile(r"v\d+$")


def paper_id(arxiv_id: str) -> str:
    """The id without its version suffix: 2501.12948v1 -> 2501.12948, hep-th/9901001v2 -> hep-th/9901001."""
    return _VERSION_RE.sub("", (arxiv_id or "").strip())


def params(arxiv_id: str) -> dict:
    return {"verb": "GetRecord", "identifier": f"oai:arXiv.org:{paper_id(arxiv_id)}",
            "metadataPrefix": "arXivRaw"}


# TeX accents in arXivRaw author strings: \"o, \"{o}, {\"o}, \c{c}, \v s; and the letters \o, \ss, \aa.
_ACCENTS = {'"': "\u0308", "'": "\u0301", "`": "\u0300", "^": "\u0302", "~": "\u0303", "=": "\u0304",
            ".": "\u0307", "u": "\u0306", "v": "\u030c", "H": "\u030b", "c": "\u0327", "k": "\u0328",
            "r": "\u030a"}
_ACCENT_RE = re.compile(r"""\\(["'`^~=.]|[uvHckr](?![A-Za-z]))\s*(?:\{\s*\\?([A-Za-z])\s*\}|\\?([A-Za-z]))""")
_LETTERS = {"ss": "ß", "aa": "å", "AA": "Å", "ae": "æ", "AE": "Æ", "oe": "œ", "OE": "Œ", "o": "ø",
            "O": "Ø", "l": "ł", "L": "Ł", "i": "ı", "j": "ȷ"}
_LETTER_RE = re.compile(r"\\(ss|aa|AA|ae|AE|oe|OE|o|O|l|L|i|j)(?![A-Za-z])(?:\{\})?")


def _detex(s: str) -> str:
    s = _ACCENT_RE.sub(lambda m: (m.group(2) or m.group(3)) + _ACCENTS[m.group(1)], s)
    s = _LETTER_RE.sub(lambda m: _LETTERS[m.group(1)], s)
    s = s.replace("{", "").replace("}", "").replace("~", " ")
    return unicodedata.normalize("NFC", " ".join(s.split()))


def split_authors(raw: str) -> list:
    """The names in an arXivRaw ``authors`` string ("A, B and C", affiliations in parentheses)."""
    s = raw or ""
    prev = None
    while prev != s:   # innermost parentheses first: "A (1), B ((1) MIT, (2) CMU)"
        prev, s = s, re.sub(r"\([^()]*\)", " ", s)
    names = []
    for part in re.split(r",|;|\band\b", s):
        name = _detex(part)
        if name and name not in names:
            names.append(name)
    return names


def _text(el, tag: str) -> Optional[str]:
    found = el.find(_RAW + tag)
    if found is None or found.text is None:
        return None
    return found.text.strip() or None


def error_code(xml: str) -> Optional[str]:
    """The OAI-PMH error code of an answer (idDoesNotExist, badArgument, ...), or None."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    err = root.find(_OAI + "error")
    return err.get("code") if err is not None else None


def parse_record(xml: str) -> Optional[dict]:
    """The entry of a GetRecord answer in feedparser's Atom-entry shape, or None when the answer is
    not one arXivRaw record (an OAI error, a deleted record, not XML)."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None
    rec = root.find(f"{_OAI}GetRecord/{_OAI}record")
    if rec is None:
        return None
    header = rec.find(_OAI + "header")
    if header is not None and header.get("status") == "deleted":
        return None
    raw = rec.find(f"{_OAI}metadata/{_RAW}arXivRaw")
    if raw is None or not _text(raw, "id"):
        return None
    pid = _text(raw, "id")
    versions = []
    for v in raw.findall(_RAW + "version"):
        try:
            when = parsedate_to_datetime(_text(v, "date") or "")
        except (TypeError, ValueError):
            when = None
        versions.append((v.get("version") or "", when))
    last = versions[-1][0] if versions else ""
    first_at = versions[0][1] if versions else None
    last_at = versions[-1][1] if versions else None
    cats = (_text(raw, "categories") or "").split()
    abs_url = f"http://arxiv.org/abs/{pid}{last}"
    return {
        "id": abs_url,
        "title": " ".join((_text(raw, "title") or "").split()),
        "summary": _text(raw, "abstract") or "",
        "authors": [{"name": n} for n in split_authors(_text(raw, "authors") or "")],
        "tags": [{"term": c} for c in cats],
        "arxiv_primary_category": {"term": cats[0]} if cats else {},
        "arxiv_comment": _text(raw, "comments"),
        "arxiv_doi": _text(raw, "doi"),
        "arxiv_journal_ref": _text(raw, "journal-ref"),
        "links": [{"href": abs_url, "rel": "alternate", "type": "text/html"},
                  {"href": f"http://arxiv.org/pdf/{pid}{last}", "title": "pdf", "rel": "related",
                   "type": "application/pdf"}],
        "published_parsed": first_at.utctimetuple() if first_at else None,
        "updated_parsed": last_at.utctimetuple() if last_at else None,
    }
