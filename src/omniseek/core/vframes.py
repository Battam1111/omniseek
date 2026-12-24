"""Video keyframes -> in-band images: the VISUAL half of omniseek_transcribe.

omniseek_transcribe gives OmniSeek a video's spoken WORDS; this gives it the PICTURE -- the slides,
diagrams, on-screen code, charts, and UI demos a talk / lecture / explainer carries that audio
alone drops (the visual-track gap of an audio-only read). It mirrors the document image
path (docreader.view_images): OmniSeek RENDERS the pixels (samples frames), the agent's own
vision reads what they MEAN.

Resolve -> something ffmpeg can read:
  * bilibili / b23.tv: the activated playurl session (asr.bilibili_playurl), lowest-res DASH
    VIDEO stream -- the visual sibling of asr._bilibili_audio (yt-dlp 412s bilibili).
  * a direct video file (.mp4 / .webm / .mov / .m4v / .mkv over http): up to _DIRECT_FULL_MAX bytes it is
    downloaded whole like any yt-dlp host; a bigger one is read IN PLACE, ffmpeg seeking by HTTP range
    requests, a few MB per frame. figure.ai's VLA_Full_Quality_MASTER_21925A.mp4 is an 856 MB 4K master:
    downloaded whole it took longer than the client waits (2026-11-30); read in place, about 5 s a frame.
  * everything else (youtube / slideslive / any yt-dlp host): metadata probe + a video-only download
    (<=480p, single stream so yt-dlp needs no ffmpeg).
Then sample frames: SCENE-detect first (catch slide/cut changes -- the right frames for a talk),
falling back to EVEN spacing when there are too few cuts (smooth animation / continuous video). An
in-place read and a cut download (below) sample evenly: scene detection decodes every frame.
The frame extraction uses the imageio ffmpeg binary directly (no PATH dependency).

Time budget: the Copilot client drops an MCP request at 180 s (the VLA_Full_Quality_MASTER call,
2026-11-30: 「MCP error -32001: Request timed out」 180.0 s after it was sent). video_frames works to
_BUDGET_S, leaving the rest for encoding and the reply: a yt-dlp download still running _FRAMES_RESERVE_S
before the budget ends is cut and the frames come from the part that arrived; no frame is started past
the budget. The reply then says what was cut and how far the frames reach (``cut``, ``reached_seconds``,
``note``), and ``timing`` gives the seconds spent getting the video and extracting frames, so a slow call
shows whether it was the download or the decode. The bilibili download has no cut (its helper is shared
with asr).

Delivery: frames are tiled into grids of at most _GRID_CELLS cells, _GRID_COLS wide, each cell labeled in
the picture with its frame number and timestamp; n frames come back as ceil(n / 9) images, split evenly.
With max_images <= _PER_FRAME_MAX and n <= max_images each frame comes back as its own image. The image
count matters: the Copilot client stops showing images after 50 in one session.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_MAX_DIM = 1456          # match docreader._VIEW_MAX_DIM (in-band downscale long edge)
_DEFAULT_N = 12
_MAX_N = 24
_SCENE_THRESH = 0.27     # ffmpeg scene-change score above which a frame is a "cut" (slide change)

_BUDGET_S = 120.0        # 180 s client limit minus 60 s for encoding, the in-band fit and the transfer
_FRAMES_RESERVE_S = 30.0  # of the budget, kept for frame extraction after a download
_FRAME_TIMEOUT_S = 60.0  # one seek-and-decode
_SEEK_WORKERS = 3        # concurrent seeks; an in-place read waits on the network, not the CPU
_DIRECT_EXTS = (".mp4", ".webm", ".mov", ".m4v", ".mkv")
_DIRECT_FULL_MAX = 64 * 1024 * 1024  # a direct file up to this size is downloaded whole (scene detection)
_GRID_CELLS = 9
_GRID_COLS = 3
_GRID_PAD = 4
_PER_FRAME_MAX = 4
_LABEL_PX = 22
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def _ts(seconds: float) -> str:
    """Seconds -> a compact clock label (M:SS or H:MM:SS) for a frame's timestamp."""
    s = int(max(seconds, 0))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def _probe_seconds(ff: str, path: str, timeout: float = 30.0) -> float:
    """Duration of a video file or URL via ffmpeg's stderr banner (no ffprobe dependency)."""
    try:
        out = subprocess.run([ff, "-i", path], capture_output=True, text=True,
                             timeout=max(1.0, timeout)).stderr
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)", out)
        if m:
            h, mn, s = m.groups()
            return int(h) * 3600 + int(mn) * 60 + float(s)
    except Exception:  # noqa: BLE001
        pass
    return 0.0


def _even_frames(ff, vid, s0, window, n, max_dim, outdir, deadline):
    """N evenly-spaced frames via fast `-ss` seeks (exact timestamps), _SEEK_WORKERS at a time, none
    started past ``deadline``. Returns (pairs, missed): pairs [(t, path)] in time order, missed the
    timestamps that gave no frame (past the end of a cut download, a failed seek, out of time)."""
    stamps = [s0 + (i + 0.5) * window / n for i in range(n)]

    def one(i):
        left = deadline - time.monotonic()
        if left < 1:
            return None
        out = os.path.join(outdir, f"e_{i:03d}.png")
        try:
            subprocess.run([ff, "-nostdin", "-loglevel", "error", "-ss", f"{stamps[i]:.2f}", "-i", vid,
                            "-frames:v", "1", "-vf", f"scale={max_dim}:-1:flags=lanczos", out],
                           capture_output=True, timeout=min(_FRAME_TIMEOUT_S, left))
        except subprocess.TimeoutExpired:
            return None
        if os.path.exists(out) and os.path.getsize(out) > 0:
            return stamps[i], out
        return None

    with ThreadPoolExecutor(max_workers=_SEEK_WORKERS) as pool:
        got = list(pool.map(one, range(n)))
    return [g for g in got if g], [stamps[i] for i, g in enumerate(got) if not g]


def _scene_frames(ff, vid, s0, window, n, max_dim, outdir, timeout):
    """Frames at scene CHANGES (slide/cut detection) -- the right frames for a talk/lecture.
    Returns [] when there are too few cuts (smooth animation / continuous video) or the pass runs out of
    ``timeout``, so the caller falls back to even sampling. Timestamps are approximate (evenly assigned
    across the kept scene frames in order): the value is catching the right FRAMES, not exact times."""
    try:
        subprocess.run([ff, "-nostdin", "-loglevel", "error", "-ss", f"{s0:.2f}", "-t", f"{window:.2f}",
                        "-i", vid,
                        "-vf", f"select=gt(scene\\,{_SCENE_THRESH}),scale={max_dim}:-1:flags=lanczos",
                        "-vsync", "vfr", "-frames:v", str(_MAX_N * 2),
                        os.path.join(outdir, "s_%03d.png")], capture_output=True, timeout=max(1.0, timeout))
        timed_out = False
    except subprocess.TimeoutExpired:
        timed_out = True
    imgs = sorted(f for f in os.listdir(outdir) if f.startswith("s_") and f.endswith(".png"))
    if timed_out or len(imgs) < max(3, n // 3):  # too few cuts -> not a slide/cut video; even-sample instead
        for f in imgs:
            try:
                os.remove(os.path.join(outdir, f))
            except OSError:
                pass
        return []
    if len(imgs) > n:  # many cuts -> keep n spread evenly across them
        idx = sorted({round(i * (len(imgs) - 1) / (n - 1)) for i in range(n)})
        imgs = [imgs[j] for j in idx]
    k = len(imgs)
    return [(s0 + (i + 0.5) * window / k, os.path.join(outdir, f)) for i, f in enumerate(imgs)]


def _layout(n: int, max_images) -> tuple:
    """(frames to take, one image per frame?, note). Grids hold at most _GRID_CELLS frames and a reply
    never has more images than max_images: when ceil(n / 9) grids would pass it, n drops to fit."""
    m = max(1, int(max_images or 1))
    if n <= m <= _PER_FRAME_MAX:
        return n, True, ""
    if -(-n // _GRID_CELLS) > m:
        fit = m * _GRID_CELLS
        return fit, False, (f"{n} frames asked; max_images={m} holds {fit} at {_GRID_CELLS} per image, "
                            f"so {fit} were taken")
    return n, False, ""


def _font():
    from PIL import ImageFont
    try:
        return ImageFont.load_default(size=_LABEL_PX)
    except TypeError:  # Pillow before 10.1: only the small fixed bitmap font
        return ImageFont.load_default()


def _label(im, text: str, font) -> None:
    """Write ``text`` white on a black box in the top-left corner of ``im``."""
    from PIL import ImageDraw
    d = ImageDraw.Draw(im)
    x0, y0, x1, y1 = d.textbbox((0, 0), text, font=font)
    d.rectangle([0, 0, x1 - x0 + 12, y1 - y0 + 10], fill="black")
    d.text((6 - x0, 5 - y0), text, fill="white", font=font)


def _png(im) -> bytes:
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _grid(cells: list, font) -> bytes:
    """[(label, RGB image)] (at most _GRID_CELLS) -> one PNG, _GRID_COLS cells wide, about _MAX_DIM px."""
    from PIL import Image as PILImage
    cols = min(_GRID_COLS, len(cells))
    rows = -(-len(cells) // cols)
    cw = (_MAX_DIM - (_GRID_COLS + 1) * _GRID_PAD) // _GRID_COLS
    w0, h0 = cells[0][1].size
    ch = max(1, min(round(cw * h0 / max(w0, 1)), cw * 2))
    sheet = PILImage.new("RGB", (cols * cw + (cols + 1) * _GRID_PAD, rows * ch + (rows + 1) * _GRID_PAD),
                         "white")
    for k, (label, im) in enumerate(cells):
        r, c = divmod(k, cols)
        cell = PILImage.new("RGB", (cw, ch), "black")
        th = im.copy()
        th.thumbnail((cw, ch), PILImage.LANCZOS)
        cell.paste(th, ((cw - th.size[0]) // 2, (ch - th.size[1]) // 2))
        _label(cell, label, font)
        sheet.paste(cell, (_GRID_PAD + c * (cw + _GRID_PAD), _GRID_PAD + r * (ch + _GRID_PAD)))
    return _png(sheet)


def _images(pairs, max_dim: int, per_frame: bool) -> tuple:
    """(PNG images, frame numbers per image) for the (timestamp, path) pairs."""
    from PIL import Image as PILImage
    from omniseek.core import docreader
    font = _font()
    frames = []
    for i, (t, p) in enumerate(pairs, 1):
        with open(p, "rb") as fh:
            im = docreader._pil_open_rgb(fh.read())
        if max(im.size) > max_dim:
            im.thumbnail((max_dim, max_dim), PILImage.LANCZOS)
        frames.append((f"#{i}  {_ts(t)}", im))
    if per_frame:
        for label, im in frames:
            _label(im, label, font)
        return [_png(im) for _l, im in frames], [[i] for i in range(1, len(frames) + 1)]
    k = -(-len(frames) // _GRID_CELLS)
    per = -(-len(frames) // k)
    out, groups = [], []
    for g in range(0, len(frames), per):
        out.append(_grid(frames[g:g + per], font))
        groups.append(list(range(g + 1, g + len(frames[g:g + per]) + 1)))
    return out, groups


def _bilibili_video_file(url: str, tmp: str):
    """Download bilibili's lowest-res DASH VIDEO stream via the activated playurl session (the
    visual sibling of asr._bilibili_audio). Returns (path, total_seconds, title) or None."""
    from omniseek.core import asr
    pl = asr.bilibili_playurl(url)
    if not pl:
        return None
    video = pl["dash"]["video"]
    if not video:
        logger.warning("bilibili: no video stream for %s", pl.get("bvid"))
        return None
    lo = min(video, key=lambda v: v.get("bandwidth", 0))  # lowest res is plenty for frames
    dest = os.path.join(tmp, "v.m4s")
    if not asr._bili_download(asr._bili_stream_urls(lo), pl["cookies"], pl["referer"], dest):
        return None
    return dest, (pl.get("duration") or 0), pl.get("title")


class _Cut(Exception):
    """Raised from the yt-dlp progress hook once the download runs past its share of the budget."""


def _ytdlp_video_file(url: str, tmp: str, cut_at: float):
    """Metadata probe + video-only download (<=480p) for any yt-dlp host, cut at monotonic ``cut_at``.
    Returns (path, total_seconds, title, cut) or None; cut is None for a whole download, else
    {"bytes", "total_bytes"} and path is the part that arrived."""
    from omniseek.core import ytdlp  # OmniSeek's yt-dlp entry: its SlidesLive extractor reads the moved player token
    with ytdlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True}) as y:
        meta = y.extract_info(url, download=False) or {}
    state = {"bytes": 0, "total_bytes": None, "cut": False}

    def hook(d):
        state["bytes"] = d.get("downloaded_bytes") or state["bytes"]
        state["total_bytes"] = d.get("total_bytes") or d.get("total_bytes_estimate") or state["total_bytes"]
        if d.get("status") == "downloading" and time.monotonic() > cut_at:
            state["cut"] = True
            raise _Cut()

    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True, "progress_hooks": [hook],
            "format": "bv*[height<=480]/b[height<=480]/b", "outtmpl": os.path.join(tmp, "v.%(ext)s")}
    try:
        with ytdlp.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=True)
    except Exception:  # noqa: BLE001  the cut surfaces as yt-dlp's own error type
        if not state["cut"]:
            raise
    files = [os.path.join(tmp, f) for f in os.listdir(tmp)
             if f.startswith("v.") and os.path.isfile(os.path.join(tmp, f))
             and (state["cut"] or not f.endswith(".part"))]
    files = [f for f in files if os.path.getsize(f) > 0]
    if not files:
        return None
    cut = {"bytes": state["bytes"], "total_bytes": state["total_bytes"]} if state["cut"] else None
    return max(files, key=os.path.getsize), (meta.get("duration") or 0), meta.get("title"), cut


def _is_direct_file(url: str) -> bool:
    p = urlparse(url)
    return (p.scheme or "").lower() in ("http", "https") and p.path.lower().endswith(_DIRECT_EXTS)


def _direct_info(url: str) -> tuple:
    """(final url, HTTP status, total bytes or None) of a direct video file; every redirect hop is
    re-validated against the SSRF guard, so ffmpeg is handed an address that already passed it."""
    from omniseek.core import portal
    return portal.call(_adirect_info, url)


async def _adirect_info(url: str) -> tuple:
    import httpx
    from omniseek.core import safeurl, upstreams
    async with upstreams.ahop_gates(request_s=25) as gates, httpx.AsyncClient(
            follow_redirects=False, timeout=25, headers={"User-Agent": _UA, "Range": "bytes=0-0"}) as client:
        r = await safeurl.awalk_redirects_revalidated(client, "GET", url, max_redirects=10, gates=gates)
        try:
            m = re.search(r"/(\d+)\s*$", r.headers.get("content-range", ""))
            if m:
                total = int(m.group(1))
            elif r.status_code == 200 and r.headers.get("content-length", "").isdigit():
                total = int(r.headers["content-length"])
            else:
                total = None
            return str(r.url), r.status_code, total
        finally:
            await r.aclose()


def _mb(n) -> str:
    return f"{(n or 0) / 1e6:.0f} MB"


def video_frames(url: str, start=None, duration=None, n: int = _DEFAULT_N,
                 max_dim: int = _MAX_DIM, max_images: int = 8, budget_s: float = _BUDGET_S) -> dict:
    """Resolve a video + sample N frames -> labeled PNG images for in-band delivery.

    Returns {"sheets": [<png bytes>, ...], "groups": [[frame numbers], ...] (one list per image),
    "per_frame", "shown", "requested", "sampling", "manifest", "title", "duration_total",
    "start_seconds", "window_seconds", "reached_seconds", "cut", "note", "timing"} (server wraps the
    images as MCP Images), or {"error": ...} on failure (with "timing" once a download was tried)."""
    from omniseek.core import _optdep
    imageio_ffmpeg = _optdep.require("imageio_ffmpeg", "asr")

    from omniseek.core.asr import _parse_ts

    n = max(1, min(int(n or _DEFAULT_N), _MAX_N))
    n, per_frame, layout_note = _layout(n, max_images)
    try:
        s0 = _parse_ts(start) or 0.0
        dur_req = _parse_ts(duration)
    except ValueError as exc:
        return {"error": str(exc)}

    # SSRF guard: video_frames takes an AGENT-controlled URL and hands it to yt-dlp / a session
    # helper / ffmpeg, a separate egress from the mainline http guard. Refuse an SSRF-class http(s) URL
    # so no branch can reach a loopback/private host (127.0.0.1:9222 CDP).
    from omniseek.core import _netguard, backup_route
    if (urlparse(url).scheme or "").lower() in ("http", "https"):
        _blk = _netguard.security_block_reason(url)
        if _blk:
            return {"error": f"refused: {_blk}"}

    t0 = time.monotonic()
    deadline = t0 + budget_s
    notes = [layout_note] if layout_note else []
    timing: dict = {}
    ff = imageio_ffmpeg.get_ffmpeg_exe()
    tmp = tempfile.mkdtemp(prefix="omniseek-vframes-")
    try:
        host = (urlparse(url).hostname or "").lower()
        cut, in_place = None, False
        if host == "bilibili.com" or host.endswith(".bilibili.com") \
                or host == "b23.tv" or host.endswith(".b23.tv"):
            res = _bilibili_video_file(url, tmp)
            if not res:
                return {"error": backup_route.with_reason(
                    "bilibili video resolve failed (activation / anti-crawler / no video stream?)")}
            vid, total, title = res
        else:
            size, direct = None, _is_direct_file(url)
            if direct:
                final, status, size = _direct_info(url)
                if status not in (200, 206):
                    return {"error": f"video file answered HTTP {status}"}
            if direct and (size is None or size > _DIRECT_FULL_MAX):
                in_place = True
                vid, title = final, os.path.basename(urlparse(final).path)
                total = _probe_seconds(ff, vid, timeout=min(30.0, deadline - time.monotonic()))
                notes.append(f"a video file of {_mb(size) if size else 'unknown size'}, read in "
                             "place by range requests instead of downloaded; frames evenly sampled")
            else:
                res = _ytdlp_video_file(url, tmp, deadline - _FRAMES_RESERVE_S)
                if not res:
                    return {"error": backup_route.with_reason(
                                "no video downloaded (host unsupported / blocked / no video stream?)"),
                            "timing": {"download_s": round(time.monotonic() - t0, 1)}}
                vid, total, title, cut = res
        timing["download_s"] = round(time.monotonic() - t0, 1)

        if not total:
            total = _probe_seconds(ff, vid)
        window = dur_req if dur_req is not None else ((total - s0) if total else 0)
        if not window or window <= 0:
            window = float(n * 5)  # last-resort cadence when duration is unknowable

        t1 = time.monotonic()
        outdir = os.path.join(tmp, "frames")
        os.makedirs(outdir)
        pairs, missed, sampling = [], [], "even"
        if not (in_place or cut):
            pairs = _scene_frames(ff, vid, s0, window, n, max_dim, outdir,
                                  timeout=min(180.0, (deadline - time.monotonic()) * 0.6))
            sampling = "scene" if pairs else "even"
        if not pairs:
            pairs, missed = _even_frames(ff, vid, s0, window, n, max_dim, outdir, deadline)
        timing["frames_s"] = round(time.monotonic() - t1, 1)

        cut_note = ""
        if cut:
            of = f" of {_mb(cut['total_bytes'])}" if cut.get("total_bytes") else ""
            cut_note = (f"download cut at the {budget_s:.0f}s budget after {_mb(cut['bytes'])}{of} "
                        f"({timing['download_s']}s)")
        if not pairs:
            why = cut_note or ("no frame finished within the time budget" if time.monotonic() >= deadline
                               else "ffmpeg produced no frames from the video")
            return {"error": backup_route.with_reason(why + (f"; {'; '.join(notes)}" if notes else "")),
                    "timing": timing}
        reached = max(t for t, _p in pairs)
        if cut_note:
            notes.append(f"{cut_note}: frames reach {_ts(reached)}"
                         + (f" of {_ts(total)}" if total else ""))
        if missed:
            notes.append(f"{len(missed)} of {n} frames not extracted, from {_ts(min(missed))} on "
                         + ("(past the part that was downloaded)" if cut else
                            "(out of the time budget)" if time.monotonic() >= deadline - 1 else
                            "(seek failed)")
                         + ("" if cut else f": frames reach {_ts(reached)}"))
        images, groups = _images(pairs, max_dim, per_frame)
        return {
            "sheets": images, "groups": groups, "per_frame": per_frame,
            "shown": len(pairs), "requested": n, "sampling": sampling,
            "manifest": [{"idx": i + 1, "section_label": _ts(t)} for i, (t, _p) in enumerate(pairs)],
            "title": title, "duration_total": total or None,
            "start_seconds": round(s0), "window_seconds": round(window), "reached_seconds": round(reached),
            "cut": cut, "note": "; ".join(notes) or None, "timing": timing,
        }
    except Exception as exc:  # noqa: BLE001 -- any failure degrades to the error dict
        logger.warning("video_frames failed %s: %s", url, exc)
        # video does not take the airport-down backup route (eye.backup_route): while it is down, say so
        return {"error": backup_route.with_reason(f"{type(exc).__name__}: {str(exc)[:160]}", exc),
                "timing": {**timing, "elapsed_s": round(time.monotonic() - t0, 1)}}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
