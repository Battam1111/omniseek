"""ai_incidents: the AI Incident Database (AIID), read from its weekly public snapshot (STRUCTURE).

The AIID (Responsible AI Collaborative) is the curated ledger of real-world AI harms: ~1.75k
incidents (deepfake abuse, chatbot harms, autonomous-vehicle crashes, biased deployments), each with
the alleged developer / deployer / harmed parties and the news reports behind it. It is OmniSeek's
safety x STRUCTURE source: the cross-incident ledger web search cannot return.

The AIID GraphQL API answers every query with 401 API_LOGIN_REQUIRED (2026-10-20). The AIID's own
bulk export for research needs no login, so the source reads that.

DESIGN: OmniSeek's bulk-file pattern (cordis_eu_source.py), with a local index on disk:
  * The snapshot page (``SNAPSHOT_PAGE``) lists one ``backup-<YYYYMMDDhhmmss>.tar.bz2`` a week (on
    Mondays, 10:00 to 12:xx UTC over the last 60), each with its size in MB, on a public Cloudflare R2
    bucket. The job ``aiid-snapshot`` (jobs.py, weekly) calls ``refresh()``: read the page, and only
    when its newest snapshot is newer than the one in use, download it, check it is whole, build the
    index, then switch to it. A query never touches the network: ``search`` ranks the local index.
  * Whole means: the bytes received equal the Content-Length, they match the size the page lists (to
    its two decimals of MB), and the bzip2 stream decodes to its end (each bzip2 block carries a CRC)
    with both wanted tables found. Nothing is switched in before all of that holds. A connection that
    falls under the low-speed limit or breaks is replaced by a new one that resumes with an HTTP Range
    request (``_adownload``; the limits and their derivation sit beside DOWNLOAD_DEADLINE_S). A failed
    check makes the job fail, and the scheduler runs it once more the next day (jobs.py retry_after_s).
  * Only the two tables this source serves are read, as streams out of the archive (nothing else is
    unpacked to disk): ``incidents.csv`` and ``reports.csv``. ``submissions`` is never read: the AIID
    terms of use exclude it from the CC BY-SA licence. The terms also exclude the ``text`` column of
    reports (the article body), so that column is dropped while reading; a report is kept as its
    link, title, outlet and date, and the article is read at its own URL.
  * An archive member whose name is absolute, contains ``..``, or that is a link (or any non-regular
    file) is skipped and logged, and its name is kept in the snapshot's meta.json.
  * Layout under ``<state>/aiid/``: ``snap-<stamp>/`` (index.json + meta.json; the newest one is in use, and
    a build gets that name only when it is whole), ``check.json`` (the last check), ``asked`` (when a search
    last started a build). After a successful switch the older ``snap-*`` directories are removed, so one
    snapshot is kept. The downloaded archive is removed by ``refresh`` whether the build succeeded or not.
  * Where no weekly job runs (a server that an app starts for itself), the first search that names this
    source starts the build in a process of its own and says so; one that finds a stale snapshot answers
    from it and starts the next.
  * ``health_check`` reports the snapshot date in use and calls the source stale when that snapshot is
    more than ``STALE_AFTER_DAYS`` old (provisional 14: one snapshot a week, so two missed ones; the
    page's history since 2025-01 has no gap over 8 days. Recalibrate after 2026-10-27 from check.json).

Licence: the AIID database is CC BY-SA 4.0 (https://incidentdatabase.ai/terms-of-use/, and
license.txt inside each snapshot); every document carries that and its incident URL in
metadata.license. Platform note: docs/platform-notes/aiid-snapshot.md.
"""

from __future__ import annotations

import bz2
import csv
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional

import anyio

from omniseek import where
from omniseek.core import diag, http, portal
from omniseek.core.sources._base import SourceBase
from omniseek.core.normalize import Document, html_fragment_text, keyword_score_filter, mk_signal, to_utc

logger = logging.getLogger(__name__)

SNAPSHOT_PAGE = "https://incidentdatabase.ai/research/snapshots/"
CITE_URL = "https://incidentdatabase.ai/cite/{iid}"
TERMS_URL = "https://incidentdatabase.ai/terms-of-use/"
CC_BY_SA_URL = "https://creativecommons.org/licenses/by-sa/4.0/"

# Provisional: a snapshot a week, so stale = two missed snapshots. The page's
# whole history (284 snapshots, 2021-03 to 2026-10) has gaps over 14 days only before 2025-01.
# Recalibrate after 2026-10-27 against the intervals check.json records.
STALE_AFTER_DAYS = 14
# A build that a search started is taken to be running for as long as the weekly job may run (jobs.py,
# aiid-snapshot budget_s).
BUILD_S = 1500

# The tables this source reads (file names inside the archive) and the ones it must never read.
WANTED = ("incidents.csv", "reports.csv")
EXCLUDED_TABLES = ("submissions",)   # not under the CC BY-SA licence (AIID terms of use, "Exclusions")
REPORT_FIELDS = ("report_number", "title", "url", "source_domain", "date_published", "language")

_SNAP_RE = re.compile(r"""href=["'](https://[^"'\s]+/(backup-(\d{14})\.tar\.bz2))["']""")
_SIZE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*MB")
_UA = "omniseek-eye (AIID weekly snapshot reader)"


def data_root() -> Path:
    return where.state() / "aiid"


# ── the snapshot page ─────────────────────────────────────────────────────────────────────────────

def parse_snapshot_page(html: str) -> list[dict]:
    """Every snapshot the page lists, oldest first: {name, stamp, url, date (ISO, UTC), size_mb}.
    ``size_mb`` is the number the page prints before the link (None when it prints none)."""
    seen: dict[str, dict] = {}
    for m in _SNAP_RE.finditer(html or ""):
        url, name, stamp = m.group(1), m.group(2), m.group(3)
        if stamp in seen:
            continue
        try:
            when = datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        before = html_fragment_text(html[max(0, m.start() - 600):m.start()])
        sizes = _SIZE_RE.findall(before)
        seen[stamp] = {"name": name, "stamp": stamp, "url": url, "date": when.isoformat(),
                       "size_mb": float(sizes[-1]) if sizes else None}
    return [seen[k] for k in sorted(seen)]


def _get_page(url: str) -> str:
    r = http.direct("GET", url, headers={"User-Agent": _UA}, timeout=60, follow_redirects=True)
    r.raise_for_status()
    return r.text


def _download(url: str, dest: Path) -> tuple[int, Optional[int], list]:
    """Sync entry for a caller on a thread: ``_adownload`` on the event loop (portal.call)."""
    return portal.call(_adownload, url, dest)


# The download's low-speed limit and retries (curl's CURLOPT_LOW_SPEED_LIMIT / LOW_SPEED_TIME, plus a resume
# with an HTTP Range request, RFC 9110 sections 14.2 and 13.1.5 If-Range). All provisional. On 2026-11-23 the
# download slowed to about 30 KB/s (27 MB of 122 MB in the 900 s budget: 26 chunks of 1 MiB, the last one
# written 8 s before the kill), so bytes kept coming and a timeout on "no bytes at all" would never have
# fired; the week before the same download took 3 s, and 30 to 100 s under load on 2026-10-20.
# On 2026-11-30 every connection ran at about 220 KB/s (6.6 MB per 30 s): the fixed floor of 8 MB per 30 s
# dropped each one, and the cap of four connections gave up after 239 s with 52.8 MB of 124.1 MB on disk,
# although every connection had moved the download forward and 361 s of the deadline were left.
#   DOWNLOAD_DEADLINE_S: the job's budget (jobs.py, aiid-snapshot budget_s=1500, the scheduler's ceiling
#     _MAX_JOB_BUDGET_S) minus 300 s for the page, the bzip2 pass and the index (measured 7.4 s on 2026-11-16,
#     up to 100 s under load); past it the download gives up, so the job ends with check.json written instead
#     of being killed half way. 124.1 MB in 1200 s needs about 103 KB/s; at the 2026-11-30 rate it takes 564 s.
#   The low-speed check, per LOW_SPEED_WINDOW_S: a connection is dropped and the download resumed from the
#     bytes already on disk on a new connection only when its rate over the window is below the rate that
#     would still finish the remaining bytes inside the deadline (remaining bytes / remaining seconds); a
#     connection on course keeps going however slow it is. Without an announced size the floor is
#     LOW_SPEED_BYTES per window (122 MB / 600 s = 203 KB/s, x 1.3 = 8 MB per 30 s). No byte for a whole
#     window (the read timeout) also drops the connection.
#   STALL_LIMIT and RETRY_PAUSE_S: the download gives up after STALL_LIMIT connections in a row that brought
#     no byte, pausing 5, 15, 30 s between them; a connection that brought bytes resets the count and the
#     pause, so a download that keeps moving forward keeps resuming until it is whole or the deadline is hit.
# Calibrate from check.json: every run records download_tries (per connection: first byte, bytes got, seconds,
# how it ended); after a few weeks set the deadline from the slowest run that still finished.
DOWNLOAD_DEADLINE_S = 1200
LOW_SPEED_WINDOW_S = 30
LOW_SPEED_BYTES = 8_000_000
STALL_LIMIT = 4
RETRY_PAUSE_S = (5, 15, 30)
_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")


class _TooSlow(Exception):
    """A connection that fell under the low-speed limit; the download resumes on a new one."""


class DownloadFailed(RuntimeError):
    """The download gave up; ``tries`` is the per-connection record for check.json."""

    def __init__(self, msg: str, tries: list) -> None:
        super().__init__(msg)
        self.tries = tries


def _validator(headers: Any) -> Optional[str]:
    """The If-Range value for a resume: a strong ETag, else Last-Modified (If-Range takes no weak ETag)."""
    etag = headers.get("etag")
    if etag and not etag.startswith("W/"):
        return etag
    return headers.get("last-modified")


def _window_floor(size: Optional[int], have: int, left_s: float, window_s: float, min_bytes: int) -> float:
    """Bytes one window must bring for the download to stay on course: the rest of the announced size spread
    over the time left (at least one window), or ``min_bytes`` when no size was announced."""
    if size is None:
        return min_bytes
    return (size - have) * window_s / max(left_s, window_s)


async def _adownload(url: str, dest: Path, *, stall_limit: int = STALL_LIMIT,
                     window_s: float = LOW_SPEED_WINDOW_S, min_bytes: int = LOW_SPEED_BYTES,
                     deadline_s: float = DOWNLOAD_DEADLINE_S, pauses: tuple = RETRY_PAUSE_S,
                     clock: Callable[[], float] = time.monotonic) -> tuple[int, Optional[int], list]:
    """Stream ``url`` to ``dest``, resuming with a Range request after a connection that broke or fell behind
    the rate the remaining bytes need. Returns (bytes on disk, the full size the server announced or None,
    tries). Raises DownloadFailed when ``stall_limit`` connections in a row bring no byte or the deadline runs
    out, and at once when more bytes arrive than the announced size."""
    import httpx

    started = clock()
    have, size, validator = 0, None, None
    tries: list = []
    stalls = 0
    while True:
        t0, got, end = clock(), 0, "ended"
        headers = {"User-Agent": _UA}
        if have:
            headers["Range"] = f"bytes={have}-"
            if validator:
                headers["If-Range"] = validator
        try:
            async with http.adirect_stream("GET", url, headers=headers, follow_redirects=True,
                                           timeout=httpx.Timeout(60, read=window_s)) as resp:
                resp.raise_for_status()
                if have and resp.status_code == 206:
                    m = _CONTENT_RANGE_RE.match(resp.headers.get("content-range", ""))
                    if not m or int(m.group(1)) != have:
                        raise DownloadFailed(f"asked for bytes from {have}, the server sent "
                                             f"{resp.headers.get('content-range')!r}", tries)
                    if m.group(3) != "*":
                        size = int(m.group(3))
                    mode = "ab"
                else:
                    # the first request, or a server that ignored the Range or whose file changed (If-Range)
                    have, mode, validator = 0, "wb", _validator(resp.headers)
                    cl = resp.headers.get("content-length")
                    size = int(cl) if cl and cl.isdigit() else None
                async with await anyio.open_file(dest, mode) as f:
                    w_start, w_bytes = clock(), 0
                    async for chunk in resp.aiter_bytes(1 << 16):
                        if size is not None and have + len(chunk) > size:
                            raise DownloadFailed(f"received more than the announced {size} bytes", tries)
                        await f.write(chunk)
                        have += len(chunk)
                        got += len(chunk)
                        w_bytes += len(chunk)
                        now = clock()
                        if now - started > deadline_s:
                            end = "deadline"
                            raise DownloadFailed(f"not done after {deadline_s:.0f} s: {have} bytes "
                                                 f"of {size}", tries)
                        if now - w_start >= window_s:
                            floor = _window_floor(size, have, deadline_s - (now - started), now - w_start,
                                                  min_bytes)
                            if w_bytes < floor:
                                raise _TooSlow(f"{w_bytes} bytes in {now - w_start:.0f} s, needed "
                                               f"{floor:.0f} to finish inside the deadline")
                            w_start, w_bytes = now, 0
            tries.append({"from": have - got, "got": got, "s": round(clock() - t0, 1), "end": end})
            return have, size, tries
        except DownloadFailed:
            tries.append({"from": have - got, "got": got, "s": round(clock() - t0, 1),
                          "end": end if end == "deadline" else "refused"})
            raise
        except (_TooSlow, httpx.TransportError, httpx.HTTPStatusError) as exc:
            end = f"{type(exc).__name__}: {str(exc)[:120]}"
            tries.append({"from": have - got, "got": got, "s": round(clock() - t0, 1), "end": end})
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500:
                raise DownloadFailed(f"the server refused: {end}", tries) from exc
            if size is not None and have == size:
                return have, size, tries   # every byte is here; only the connection's close went wrong
            stalls = 0 if got else stalls + 1
            if stalls >= stall_limit or clock() - started > deadline_s:
                raise DownloadFailed(f"gave up after {len(tries)} connections ({stalls} in a row brought no "
                                     f"byte), {have} bytes of {size}: {end}", tries) from exc
            await anyio.sleep(pauses[min(max(stalls - 1, 0), len(pauses) - 1)])


def check_whole(snap: dict, received: int, content_length: Optional[int]) -> str:
    """'' when the download is whole by size, else why not. The bzip2 pass checks the rest."""
    if received <= 0:
        return "nothing received"
    if content_length is None and snap.get("size_mb") is None:
        return "neither a Content-Length nor a listed size to check the download against"
    if content_length is not None and received != content_length:
        return f"received {received} bytes, Content-Length says {content_length}"
    if snap.get("size_mb") is not None and abs(received / 1e6 - snap["size_mb"]) > 0.0051:
        return f"received {received / 1e6:.3f} MB, the page lists {snap['size_mb']} MB"
    return ""


# ── reading the archive ───────────────────────────────────────────────────────────────────────────

def unsafe_member_reason(m: tarfile.TarInfo) -> str:
    """Why an archive member must not be used ('' when it may): absolute names, '..' parts, links and
    any other non-regular, non-directory member."""
    name = m.name or ""
    if name.startswith("/") or name.startswith("\\") or re.match(r"^[A-Za-z]:", name):
        return "absolute path"
    if ".." in PurePosixPath(name.replace("\\", "/")).parts:
        return "contains '..'"
    if m.issym() or m.islnk():
        return "link"
    if not (m.isfile() or m.isdir()):
        return "not a regular file"
    return ""


def _json_list(s: Any) -> list:
    try:
        v = json.loads(s or "[]")
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _entity_names(s: Any) -> list[str]:
    """An AIID entity list (JSON array of slugs such as "deepfake-creators") -> readable names."""
    return [str(x).replace("-", " ").strip() for x in _json_list(s) if str(x).strip()]


class _ReadOnly(io.RawIOBase):
    """A member of a stream-mode tar as a plain readable stream (the member object has no
    seekable(), which io.TextIOWrapper asks for)."""

    def __init__(self, f: Any) -> None:
        self._f = f

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        data = self._f.read(len(b))
        b[:len(data)] = data
        return len(data)


def read_archive(path: Path) -> dict:
    """Stream the archive once: read the wanted tables, skip unsafe members, never read the excluded
    ones. Returns {incidents: [row], reports: {number: row}, skipped: [{name, reason}],
    excluded: [name], members: n}. Raises when the bzip2/tar stream is damaged or a wanted table is
    missing, so a partial archive is never used."""
    old_limit = csv.field_size_limit()
    # Report article bodies can exceed the 128 KiB default. The largest a C long holds everywhere: on Windows
    # it has 32 bits, and sys.maxsize raises OverflowError there.
    csv.field_size_limit(2**31 - 1)
    incidents: list[dict] = []
    reports: dict[str, dict] = {}
    found: dict[str, str] = {}
    skipped: list[dict] = []
    excluded: list[str] = []
    n = 0
    try:
        with bz2.BZ2File(path) as bz, tarfile.open(fileobj=bz, mode="r|") as tar:
            for m in tar:
                n += 1
                why = unsafe_member_reason(m)
                if why:
                    skipped.append({"name": m.name, "reason": why})
                    logger.warning("ai_incidents: skipped archive member %r (%s)", m.name, why)
                    continue
                if not m.isfile():
                    continue
                base = PurePosixPath(m.name).name
                if any(base.startswith(t) for t in EXCLUDED_TABLES):
                    excluded.append(m.name)
                    continue
                if base not in WANTED or "translations" in PurePosixPath(m.name).parts:
                    continue
                if base in found:
                    skipped.append({"name": m.name, "reason": f"second {base} (used {found[base]})"})
                    logger.warning("ai_incidents: skipped archive member %r (second %s)", m.name, base)
                    continue
                found[base] = m.name
                fh = tar.extractfile(m)
                text = io.TextIOWrapper(io.BufferedReader(_ReadOnly(fh), 1 << 20), encoding="utf-8",
                                        errors="replace", newline="")
                if base == "incidents.csv":
                    for row in csv.DictReader(text):
                        incidents.append({k: row.get(k) or "" for k in (
                            "incident_id", "date", "reports", "title", "description",
                            "Alleged deployer of AI system", "Alleged developer of AI system",
                            "Alleged harmed or nearly harmed parties")})
                else:
                    for row in csv.DictReader(text):   # the text column is read past, never kept
                        num = (row.get("report_number") or "").strip()
                        if num:
                            reports[num] = {k: (row.get(k) or "").strip() for k in REPORT_FIELDS}
            # Read the compressed stream to its end: BZ2File checks every block's CRC and raises
            # EOFError when the stream stops before its end-of-stream marker (a truncated file).
            while bz.read(1 << 20):
                pass
    finally:
        csv.field_size_limit(old_limit)
    missing = [w for w in WANTED if w not in found]
    if missing:
        raise RuntimeError(f"archive has no {', '.join(missing)}")
    if not incidents:
        raise RuntimeError("incidents.csv has no rows")
    return {"incidents": incidents, "reports": reports, "skipped": skipped, "excluded": excluded,
            "members": n, "tables": found}


def build_records(parsed: dict) -> list[dict]:
    """Join each incident to its reports (by report number). One compact record per incident."""
    reports = parsed["reports"]
    out: list[dict] = []
    for row in parsed["incidents"]:
        iid = (row.get("incident_id") or "").strip()
        title = (row.get("title") or "").strip()
        if not iid.isdigit() or not title:
            continue
        reps = []
        for num in _json_list(row.get("reports")):
            r = reports.get(str(num))
            if r and r.get("url"):
                reps.append(dict(r))
        out.append({
            "incident_id": int(iid), "title": title, "date": (row.get("date") or "").strip()[:10],
            "description": (row.get("description") or "").strip(),
            "deployers": _entity_names(row.get("Alleged deployer of AI system")),
            "developers": _entity_names(row.get("Alleged developer of AI system")),
            "harmed": _entity_names(row.get("Alleged harmed or nearly harmed parties")),
            "reports": reps,
        })
    out.sort(key=lambda r: -r["incident_id"])
    return out


# ── the weekly refresh (the job) ──────────────────────────────────────────────────────────────────

def in_use(root: Optional[Path] = None) -> Optional[Path]:
    """The directory of the newest whole snapshot (its name says that it is whole, see the layout above)."""
    whole = [p for p in (root or data_root()).glob("snap-*") if re.fullmatch(r"snap-\d+", p.name)]
    return max(whole, key=lambda p: p.name, default=None)


def current_meta(root: Optional[Path] = None) -> Optional[dict]:
    cur = in_use(root)
    try:
        return json.loads((cur / "meta.json").read_text(encoding="utf-8")) if cur else None
    except (OSError, ValueError):
        return None


def last_failure(root: Path) -> str:
    """What the last check says of itself when it failed, else ""."""
    try:
        last = json.loads((root / "check.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return (f"; the last check ({last.get('checked_at', '?')[:10]}) failed: {last.get('error', '')[:120]}"
            if last.get("outcome") == "failed" else "")


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _remove_own(path: Path) -> None:
    """Remove a file or directory this module made (old snapshots, downloads, half builds)."""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
    except OSError as exc:
        logger.warning("ai_incidents: could not remove %s: %s", path, exc)


def refresh(root: Optional[Path] = None, *, get_page: Callable[[str], str] = _get_page,
            download: Callable[[str, Path], tuple] = _download,
            now: Optional[float] = None) -> dict:
    """The weekly check. Returns a summary (also written to <root>/check.json): outcome is one of
    unchanged | installed | failed. Never raises for an upstream or archive problem: a failure keeps
    the snapshot in use, and health_check calls it stale once it is STALE_AFTER_DAYS old.
    ``download`` returns (bytes, announced size or None) or that plus the per-connection tries."""
    root = root or data_root()
    root.mkdir(parents=True, exist_ok=True)
    started = time.time() if now is None else now
    summary: dict = {"checked_at": datetime.fromtimestamp(started, timezone.utc).isoformat(),
                     "outcome": "failed", "error": ""}
    for leftover in list(root.glob("download-*")) + list(root.glob("*.building-*")):
        _remove_own(leftover)   # a run killed half way leaves these behind
    archive: Optional[Path] = None
    try:
        snaps = parse_snapshot_page(get_page(SNAPSHOT_PAGE))
        if not snaps:
            raise RuntimeError("the snapshot page lists no backup-*.tar.bz2")
        latest = snaps[-1]
        summary["latest_listed"] = latest["name"]
        summary["listed"] = len(snaps)
        cur = current_meta(root) or {}
        if cur.get("stamp") and cur["stamp"] >= latest["stamp"]:
            summary.update(outcome="unchanged", in_use=cur.get("name"))
            return summary
        archive = root / f"download-{latest['stamp']}.tar.bz2"
        t0 = time.monotonic()
        got = download(latest["url"], archive)
        received, clen = got[0], got[1]
        if len(got) > 2:
            summary["download_tries"] = got[2]
        t_download = time.monotonic() - t0
        bad = check_whole(latest, received, clen)
        if bad:
            raise RuntimeError(f"download not whole: {bad}")
        t1 = time.monotonic()
        parsed = read_archive(archive)
        t_unpack = time.monotonic() - t1
        t2 = time.monotonic()
        records = build_records(parsed)
        final = root / f"snap-{latest['stamp']}"
        building = root / f"snap-{latest['stamp']}.building-{os.getpid()}"
        building.mkdir()
        _write_json(building / "index.json", records)
        meta = {
            "name": latest["name"], "stamp": latest["stamp"], "date": latest["date"],
            "url": latest["url"], "size_mb": latest["size_mb"], "bytes": received,
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "incidents": len(records), "reports": len(parsed["reports"]),
            "linked_reports": sum(len(r["reports"]) for r in records),
            "tables": parsed["tables"], "members": parsed["members"],
            "skipped_members": parsed["skipped"], "excluded_members": parsed["excluded"],
        }
        t_index = time.monotonic() - t2
        meta["timings_s"] = {"download": round(t_download, 2), "unpack": round(t_unpack, 2),
                             "index": round(t_index, 2)}
        _write_json(building / "meta.json", meta)
        if final.exists():
            _remove_own(final)
        os.replace(building, final)
        _remove_own(root / "current")   # a link that versions before 2026-12-24 kept (Windows makes none)
        for old in root.glob("snap-*"):
            if old.name != final.name:
                _remove_own(old)
        summary.update(outcome="installed", in_use=latest["name"], incidents=len(records),
                       reports=len(parsed["reports"]), skipped_members=parsed["skipped"],
                       timings_s=meta["timings_s"])
        return summary
    except Exception as exc:  # noqa: BLE001 -- recorded, the snapshot in use stays
        summary["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
        if isinstance(exc, DownloadFailed):
            summary["download_tries"] = exc.tries
        logger.warning("ai_incidents: weekly snapshot check failed: %s", summary["error"])
        diag.note("ai_incidents.refresh", url=SNAPSHOT_PAGE, exc=exc)
        return summary
    finally:
        if archive is not None:
            _remove_own(archive)
        try:
            _write_json(root / "check.json", summary)
        except OSError as exc:
            logger.warning("ai_incidents: could not write check.json: %s", exc)


# ── the source ────────────────────────────────────────────────────────────────────────────────────

def record_to_doc(rec: dict, meta: dict) -> Document:
    iid = rec["incident_id"]
    cite = CITE_URL.format(iid=iid)
    bits = [rec.get("description") or ""]
    if rec.get("developers"):
        bits.append("Developer: " + ", ".join(rec["developers"]))
    if rec.get("deployers"):
        bits.append("Deployer: " + ", ".join(rec["deployers"]))
    if rec.get("harmed"):
        bits.append("Harmed: " + ", ".join(rec["harmed"]))
    reports = rec.get("reports") or []
    return Document(
        source="ai_incidents",
        source_id=str(iid),
        url=cite,
        title=rec["title"],
        content="\n".join(b for b in bits if b).strip() or rec["title"],
        author=", ".join(rec.get("deployers") or rec.get("developers") or []) or None,
        date=to_utc(rec.get("date")),
        signals=mk_signal("reports", len(reports), kind="engagement", by="aiid/reports") if reports else {},
        tags=["ai-incident"],
        metadata={
            "incident_id": iid,
            "developers": rec.get("developers") or [],
            "deployers": rec.get("deployers") or [],
            "harmed_parties": rec.get("harmed") or [],
            "reports": reports,   # drill-in handles: each report's own URL (omniseek_read it)
            "snapshot": meta.get("name"), "snapshot_date": meta.get("date"),
            "license": (f"CC BY-SA 4.0 ({CC_BY_SA_URL}); source: AI Incident Database, {cite} "
                        f"(terms {TERMS_URL}); report articles keep their own rights, read them at "
                        f"their URLs"),
        },
    )


class AIIncidentsAdapter(SourceBase):
    name = "ai_incidents"
    backend = "aiid"
    needs_credentials = False
    kind = "lookup"
    domains = ["safety"]
    modes = ["STRUCTURE"]
    cache_ttl = 0   # a local index: nothing to cache
    coverage = {"since": "1983", "until": None, "gaps": [],
                "note": "every incident in the newest weekly AIID snapshot, read from an index on this "
                        "computer; search is over title, description and the named parties"}
    license = (f"CC BY-SA 4.0 ({CC_BY_SA_URL}): AI Incident Database snapshot, "
               f"https://incidentdatabase.ai (terms {TERMS_URL}); submissions and report article "
               f"texts are excluded and not kept")
    samples = [{"query": "deepfake"}, {"query": "autonomous vehicle"}, {"query": "chatbot"}]
    description = (
        "AI Incident Database (AIID): the curated ledger of real-world AI HARMS (~1.75k incidents), "
        "read from the AIID's weekly public snapshot into a local index: search incidents by keyword "
        "(deepfake, chatbot, autonomous vehicle, facial recognition, biased hiring) -> each with the "
        "alleged developer + deployer, harmed parties, date, and the report links to drill into. "
        "STRUCTURE, keyless, CC BY-SA 4.0. AI 事故库: 真实世界 AI 伤害事件账本 (每周快照, 本地查)")

    def __init__(self, root: Optional[Path] = None) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._loaded_for: Optional[tuple] = None
        self._docs: list[Document] = []

    @property
    def explicit_only(self) -> str:
        """Out of the broad sweep while there is no index: every search would only name it as failed."""
        return "" if current_meta(self._root) else ("its index is not on this computer yet: naming the source "
                                                    "builds it (a download of about 170 MB)")

    def _load(self) -> list[Document]:
        cur = in_use(self._root)
        try:
            key = (str(cur), (cur / "index.json").stat().st_mtime_ns) if cur else None
        except OSError:
            key = None
        if key is None:
            return []
        with self._lock:
            if self._loaded_for == key:
                return self._docs
            try:
                records = json.loads((cur / "index.json").read_text(encoding="utf-8"))
                meta = json.loads((cur / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("ai_incidents: local index unreadable: %s", exc)
                return []
            self._docs = [record_to_doc(r, meta) for r in records]
            self._loaded_for = key
            return self._docs

    def _build(self) -> str:
        """Start a build in a process of its own, unless a search started one a moment ago, and say how it stands."""
        def at(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return 0.0

        root = self._root or data_root()
        asked = root / "asked"
        since = time.time() - at(asked)
        if since < BUILD_S and at(root / "check.json") > at(asked):
            return (f"its index could not be built on this computer{last_failure(root)}; a search in "
                    f"{(BUILD_S - since) / 60:.0f} min tries again")
        if since >= BUILD_S and self._root is None and not where.not_live_reason():
            root.mkdir(parents=True, exist_ok=True)
            asked.touch()
            subprocess.Popen(
                [sys.executable, "-m", "omniseek.core.job_runner", __name__, "refresh"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            since = 0.0
        return (f"its index is being built on this computer (about 170 MB to download, started {since / 60:.0f} "
                "min ago): ask again in a few minutes")

    def search(self, query: str, limit: int = 10) -> list[Document]:
        docs = self._load()
        if not docs:
            diag.note("ai_incidents.no_answer", body=self._build())
            return []
        made = to_utc(docs[0].metadata.get("snapshot_date"))
        if made and (datetime.now(timezone.utc) - made).days > STALE_AFTER_DAYS:
            self._build()   # this answer still comes from the snapshot that is here
        q = (query or "").strip()
        hits = docs if not q else keyword_score_filter(docs, q)
        return [d.model_copy(deep=True) for d in hits[:max(0, int(limit))]]

    async def afetch_url(self, url: str) -> Optional[Document]:
        m = re.match(r"^https?://(?:www\.)?incidentdatabase\.ai/cite/(\d+)/?(?:[?#].*)?$", url or "")
        if not m:
            return None
        iid = m.group(1)
        for d in await anyio.to_thread.run_sync(self._load, limiter=portal.IO_LANE):  # local index read OFF loop
            if d.source_id == iid:
                return d.model_copy(deep=True)
        return None

    def health_check(self) -> tuple[Optional[bool], str]:
        """The snapshot in use and its age (stale past STALE_AFTER_DAYS), the last weekly check, and
        one HEAD of the snapshot page (the path the weekly refresh depends on)."""
        root = self._root or data_root()
        meta = current_meta(root)
        last_txt = last_failure(root)
        if not meta or not self._load():
            return False, "no index on this computer yet: a search that names this source builds it" + last_txt
        try:
            snap_at = datetime.fromisoformat(meta["date"])
        except (KeyError, TypeError, ValueError):
            return False, "local AIID snapshot has no readable date" + last_txt
        age = (datetime.now(timezone.utc) - snap_at).total_seconds() / 86400
        head = (f"snapshot {snap_at.date().isoformat()} ({meta.get('incidents')} incidents, "
                f"{meta.get('reports')} reports), {age:.1f} days old")
        if age > STALE_AFTER_DAYS:
            return False, f"STALE: {head} (> {STALE_AFTER_DAYS} days without a newer one){last_txt}"
        try:
            r = http.direct("HEAD", SNAPSHOT_PAGE, headers={"User-Agent": _UA}, timeout=20,
                            follow_redirects=True)
        except Exception as exc:  # noqa: BLE001
            return False, f"{head}; snapshot page unreachable: {type(exc).__name__}: {str(exc)[:80]}"
        if r.status_code == 429:
            return None, f"{head}; snapshot page answered HTTP 429 (rate limited, not verified)"
        if r.status_code != 200:
            return False, f"{head}; snapshot page HTTP {r.status_code}{last_txt}"
        return True, f"{head}; snapshot page HTTP 200{last_txt}"


from omniseek.core.fetcher import register_adapter  # noqa: E402

register_adapter(AIIncidentsAdapter())
