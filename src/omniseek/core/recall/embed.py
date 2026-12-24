"""Perception-memory index — the EMBEDDER (Phase-2 vector/semantic layer).

Runs Qwen3-Embedding-0.6B in a dedicated idle-exiting child process (``omniseek.embed_worker``),
mirroring ``omniseek.asr_worker`` + ``omniseek.core.asr_sched``. OmniSeek's long-lived HTTP process
never imports torch or sentence-transformers, so the ~1.16 GB GPU weights + ~0.8 GB MPSGraph
malloc heap live strictly inside the child and return 100% to macOS when the child exits on idle
(in-process MPS unload leaks ~23 MB/cycle; brain:
pit-torch-model-unload-in-long-lived-process-residue-grows-2026-11-10).

This is the ONLY place the model + its asymmetric prefix scheme live, keyed to ``MODEL_VERSION`` —
a model / dim / prefix change bumps the version, the old vectors simply fall out of the live matrix
(lexical-only until backfilled), and cross-space cosine is mechanically impossible. FAIL-OPEN at
every layer: if weights or sentence-transformers are absent, the vector layer disables itself and
OmniSeek degrades to Phase-1 lexical (never an error, never blocks boot). One forward ``Lock`` so a
query-embed and an ingest-embed never run concurrently, with foreground query priority.
"""

from __future__ import annotations

import atexit
import base64
import importlib.util
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import numpy as np
from omniseek import embed_worker as _worker, where
from omniseek.core import _childlines

logger = logging.getLogger(__name__)

MODEL_PATH = _worker.MODEL_PATH
DIM = _worker.DIM
# Qwen3-Embedding: the instruct prefix goes on the QUERY side only; documents embed raw.
_QUERY_PREFIX = "Instruct: Given a query, retrieve relevant documents.\nQuery: "
# Stamps every stored vector AND gates the live matrix. Bump on ANY model/dim/prefix change → the
# old-version vectors drop out of the matrix until re-embedded (fail-open), never a mixed space.
MODEL_VERSION = "qwen3-emb-0.6b/d1024/qprefix-v1"
# How alike (cosine, THIS model's) a query and a stored document must be to be found by meaning
# (recall.hybrid). An index always has fifty nearest documents, however far from the question they
# are, and ranks alone cannot say so: "智能插座 计量 远程重启 服务器" (a smart plug with a meter) had nine
# software packages in its top ten, the nearest of them at 0.50. Measured 2026-12-25 on 60 recorded
# searches whose top tens were graded: documents on the topic among the first ten 0.720 without a
# floor, 0.758 at 0.45, 0.787 at 0.50, 0.797 at 0.55, 0.802 at 0.60, 0.800 at 0.65, and 0.798 with
# nothing found by meaning at all: the floor takes the harm away, and what is left still brings an
# English paper to a Chinese question. 0.60 is the middle of the flat part; measure again with a new model.
ALIKE = 0.60

# Re-exported pure helpers/constants so existing callers/tests/docs keep the same surface.
_LEN_LADDER = _worker._LEN_LADDER
_LEN_STEP_PAST_LADDER = _worker._LEN_STEP_PAST_LADDER
_MPS_BUF_CAP = _worker._MPS_BUF_CAP
_ATTN_IMPL = _worker._ATTN_IMPL
_bucket_len = _worker._bucket_len
_token_groups = _worker._token_groups

_disabled = False
_load_lock = threading.Lock()
_fwd_lock = threading.Lock()   # serialize forwards & worker lifecycle (query + ingest never concurrent)

# CALIBRATED 2026-08-17 against warm forwards over real indexed text on this deployment, with the
# query embed at a 28 ms median for reference. Lock held per chunk, and cost per document:
#   chunk  1 -> 677 ms held, 677 ms/doc   fixed per-call overhead dominates; never go below 2
#   chunk  2 -> 342 ms held, 171 ms/doc
#   chunk  4 -> 445 ms held, 111 ms/doc   the knee, and what this is set to
#   chunk  8 -> 862 ms held, 108 ms/doc
#   chunk 16 -> 1489 ms held, 93 ms/doc
# That is a GPU. On a processor alone one text takes seconds and there is no overhead to share, so there, and
# until the worker has said what it runs on, a chunk is one text: a query waits for one at most.
_PASSAGE_LOCK_CHUNK = 4
_on_a_gpu = False
_queries_waiting = 0
_queries_lock = threading.Lock()
_YIELD_MAX_S = 2.0

# 依据 2026-12-10 线上 organ.eye-http.err 11 小时 198 次 CallToolRequest 间隔分布（p75=184s、p90=715s；
# 600s 时约 42% 时段释放 2.0 GB 内存与显存，重起频率仅 1.7 次/小时，热态 OS 缓存重起耗时 ~10.5s）。
# 12-24 照读数定下：12-11 起 13 天重起 319 次（每小时 1 次），起好中位 6.7 s、最慢 45 s；12-12 起 omniseek_search 相邻两次隔 600 s 以上的 309 回，
# 落在 600-900s 的只有 72 回，放宽到 900s 省不了几次。环境变量 OMNISEEK_EMBED_IDLE_EXIT_S 可覆写（<=0 表示不空闲退出）。
IDLE_EXIT_S_DEFAULT = 600.0
_IDLE_POLL_S = 15.0
# 依据 2026-12-10 the host machine 实测冷起耗时 10.5-13.3s、4 条文本单批前向 ~0.45s，留 120s（约冷起 9 倍）防卡死拖死调用方；
# 12-24 照读数定下：319 次冷起最慢 45 s，没有一次超时。
_CALL_TIMEOUT_S = 120.0

# Diagnostic breadcrumb for the LAST forward through _encode, whichever thread it belonged to.
LAST_TIMING: dict = {}


def idle_exit_s() -> float:
    """Seconds of no embed call after which the child worker exits (<=0: keep until parent exits)."""
    raw = os.environ.get("OMNISEEK_EMBED_IDLE_EXIT_S", "").strip()
    if not raw:
        return IDLE_EXIT_S_DEFAULT
    try:
        return float(raw)
    except ValueError:
        return IDLE_EXIT_S_DEFAULT


def _yield_to_queries() -> None:
    """Before a passage chunk takes the forward lock: wait while a query embed is waiting or running."""
    end = time.monotonic() + _YIELD_MAX_S
    while _queries_waiting > 0 and time.monotonic() < end:
        time.sleep(0.005)


class _Worker:
    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self.pid = proc.pid
        self.answers = _childlines.ChildLines(proc.stdout, "embed-worker-answers")
        self.started = time.monotonic()
        self.last_use = self.started
        self.calls = 0

    def alive(self) -> bool:
        return self.proc.poll() is None


_proc_worker: Optional[_Worker] = None
_ended_at = 0.0
_idle_stop = threading.Event()
_idle_thread: Optional[threading.Thread] = None


def _kill_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:  # noqa: BLE001
        pass


def _spawn_locked() -> _Worker:
    """Caller holds _fwd_lock."""
    global _proc_worker
    from omniseek.core import scratch
    pkg_root = str(Path(__file__).resolve().parents[3])
    env = dict(os.environ)
    env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.setdefault("PYTHONUNBUFFERED", "1")
    env.setdefault("HF_HUB_OFFLINE", "1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "omniseek.embed_worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
        close_fds=True,
    )
    scratch.claim(proc.pid)
    w = _Worker(proc)
    _proc_worker = w
    since = f"{time.monotonic() - _ended_at:.0f}s after the last one ended" if _ended_at else "first"
    logger.info("recall embed: worker %d started (%s)", w.pid, since)
    _ensure_idle_watch()
    return w


def _end_locked(reason: str, kill: bool = False) -> None:
    """Caller holds _fwd_lock."""
    global _proc_worker, _ended_at
    w, _proc_worker = _proc_worker, None
    if w is None:
        return
    try:
        if kill:
            _kill_proc(w.proc)
        else:
            try:
                if w.proc.stdin:
                    w.proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            w.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _kill_proc(w.proc)
            try:
                w.proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("recall embed: worker %d did not end cleanly (%s)", w.pid, exc)
    try:
        if w.proc.stdin:
            w.proc.stdin.close()
    except Exception:  # noqa: BLE001
        pass
    _ended_at = time.monotonic()
    swept = {}
    try:
        from omniseek.core import scratch
        swept = scratch.sweep_pid(w.pid)
    except Exception:  # noqa: BLE001
        pass
    logger.info("recall embed: worker %d ended (%s) after %d call(s), %.0fs; removed %d MPSGraph dirs",
                w.pid, reason, w.calls, time.monotonic() - w.started, swept.get("mpsgraph_dirs", 0))


def _idle_loop() -> None:
    global _idle_thread
    while not _idle_stop.wait(_IDLE_POLL_S):
        limit = idle_exit_s()
        if limit <= 0 or not _fwd_lock.acquire(blocking=False):
            continue
        try:
            w = _proc_worker
            if w is None:
                _idle_thread = None
                return
            idle = time.monotonic() - w.last_use
            if not w.alive():
                _end_locked("found ended")
            elif idle >= limit:
                _end_locked(f"idle {idle:.0f}s >= {limit:.0f}s")
        finally:
            _fwd_lock.release()
    # Shutdown stop requested: tear down any running worker cleanly.
    if _fwd_lock.acquire(timeout=3.0):
        try:
            if _proc_worker is not None:
                _end_locked("parent stopping")
        finally:
            _fwd_lock.release()


def _ensure_idle_watch() -> None:
    global _idle_thread
    if _idle_thread is not None and _idle_thread.is_alive():
        return
    _idle_stop.clear()
    t = threading.Thread(target=_idle_loop, name="embed-worker-idle", daemon=True)
    _idle_thread = t
    t.start()
    try:
        from omniseek.core import lifecycle
        lifecycle.register_loop("embed-worker-idle", _idle_stop, t)
    except Exception as exc:  # noqa: BLE001
        logger.debug("recall embed: idle watcher not registered with lifecycle (%s)", exc)


def stop_worker(reason: str = "requested") -> None:
    """Stop the embed child process if running (called on idle / memguard release / process exit)."""
    with _fwd_lock:
        if _proc_worker is not None:
            _end_locked(reason)


def worker_pid() -> Optional[int]:
    """PID of the live embed child process, or None when idle / stopped."""
    w = _proc_worker
    return w.pid if (w is not None and w.alive()) else None


atexit.register(stop_worker, "process exit")


def _exchange_locked(req: dict, timeout_s: float = _CALL_TIMEOUT_S) -> Optional[dict]:
    """Send one JSON request to the worker and read one JSON response. Caller holds _fwd_lock."""
    global _disabled
    if _disabled:
        return None
    if not os.path.isdir(MODEL_PATH):
        logger.warning("recall embedder DISABLED: weights not at %s", MODEL_PATH)
        _disabled = True
        return None
    for attempt in range(2):
        w = _proc_worker
        if w is not None and not w.alive():
            _end_locked("found ended")
            w = None
        if w is None:
            try:
                w = _spawn_locked()
            except Exception as exc:  # noqa: BLE001
                logger.warning("recall embedder DISABLED (worker spawn failed): %s", exc)
                _disabled = True
                return None
        payload = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
        w.answers.drop()
        try:
            w.proc.stdin.write(payload)
            w.proc.stdin.flush()
        except OSError:
            _end_locked("write failed", kill=True)
            if attempt == 0:
                continue
            return None
        try:
            line = w.answers.take(timeout_s)
        except queue.Empty:
            _end_locked(f"timeout after {timeout_s:.0f}s", kill=True)
            logger.warning("recall embed worker timed out after %.0fs", timeout_s)
            return None
        if line is None:
            code = w.proc.poll()
            _end_locked(f"eof (exit {code})")
            continue                         # once more with a fresh worker, then give up
        w.calls += 1
        w.last_use = time.monotonic()
        try:
            ans = json.loads(line.decode("utf-8"))
        except ValueError as exc:
            _end_locked(f"bad json ({exc})", kill=True)
            return None
        if not ans.get("ok") and ans.get("fatal"):
            logger.warning("recall embedder DISABLED (worker load failed): %s", ans.get("error"))
            _disabled = True
            _end_locked("fatal load error")
            return None
        return ans
    return None


def available() -> bool:
    """True if the embedder is usable (not disabled) and weights exist. Does NOT force a load."""
    return not _disabled and os.path.isdir(MODEL_PATH)


def _encode(texts: list[str], prefix: str) -> Optional[np.ndarray]:
    global _on_a_gpu
    if _disabled:
        return None
    try:
        _t0 = time.perf_counter()
        with _fwd_lock:
            _t1 = time.perf_counter()
            ans = _exchange_locked({"op": "encode", "texts": [prefix + (t or "") for t in texts]})
        _t2 = time.perf_counter()
        if not ans or not ans.get("ok"):
            if ans and ans.get("error"):
                logger.warning("recall embed failed: %s", ans["error"])
            return None
        _on_a_gpu = ans.get("device") != "cpu"
        raw = base64.b64decode(ans["b64"])
        shape = tuple(ans["shape"])
        v = np.frombuffer(raw, dtype=np.float32).reshape(shape).copy()
        LAST_TIMING.update(wait_ms=round((_t1 - _t0) * 1000, 1),
                           fwd_ms=round((_t2 - _t1) * 1000, 1), n=len(texts))
        return v
    except Exception as exc:  # noqa: BLE001 — fail-open: degrades to lexical, never raises up
        logger.warning("recall embed failed: %s", exc)
        return None


def embed_passage(texts: list[str]) -> Optional[np.ndarray]:
    """Embed documents (NO prefix), a chunk at a time (``_PASSAGE_LOCK_CHUNK``), a waiting query between two
    of them. Returns (N, DIM) float32 L2-normalized, or None on failure."""
    parts: list = []
    done = 0
    while done < len(texts):
        _yield_to_queries()
        got = _encode(texts[done:done + (_PASSAGE_LOCK_CHUNK if _on_a_gpu else 1)], prefix="")
        if got is None:
            return None
        parts.append(got)
        done += len(got)
    return np.concatenate(parts) if parts else None


def embed_query(text: str) -> Optional[np.ndarray]:
    """Embed ONE query (with the instruct prefix). Returns (DIM,) float32 or None. Passage chunks give
    way while it waits (_yield_to_queries)."""
    global _queries_waiting
    with _queries_lock:
        _queries_waiting += 1
    try:
        v = _encode([text or ""], prefix=_QUERY_PREFIX)
    finally:
        with _queries_lock:
            _queries_waiting -= 1
    return None if v is None else v[0]


def warm() -> None:
    """Lazy-mode warmup: verify weights path only without pinning the child process at boot.
    The child spawns on the first real vector embed and exits after idle_exit_s()."""
    global _disabled
    try:
        if not os.path.isdir(MODEL_PATH):
            # Not a fault where the extra was never installed: the start line already lists it as optional.
            wanted = importlib.util.find_spec("sentence_transformers") is not None
            logger.log(logging.WARNING if wanted else logging.DEBUG,
                       "recall embedder DISABLED: weights not at %s", MODEL_PATH)
            _disabled = True
    except Exception:  # noqa: BLE001
        pass
