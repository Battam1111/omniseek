"""The embedding worker: a child process OmniSeek starts to run Qwen3-Embedding-0.6B in.

Why a child: Qwen3-Embedding-0.6B on MPS holds ~1.16 GB of GPU driver memory plus ~0.8 GB of CPU
MALLOC_SMALL (MPSGraph caches and torch/sentence-transformers runtime). In-process unload on MPS
leaves ~23 MB/cycle of unrecoverable residue (brain:
pit-torch-model-unload-in-long-lived-process-residue-grows-2026-11-10), so inside OmniSeek's
long-lived HTTP server the model stayed permanently pinned (~2.7 GB footprint even when idle for
hours). In a child process it ends cleanly with the child: the parent (omniseek.core.recall.embed)
starts one worker on demand, sends it one encode request at a time, and stops it after idle timeout.
OmniSeek's own process never imports torch or sentence-transformers.

Protocol: one JSON object per line on stdin, one JSON object per line back on the dedicated answer
channel (original stdout fd, dup'd away from fd 1 so stray library prints go to stderr).
  Request:  {"op": "warm"} | {"op": "encode", "texts": [...]}
  Response: {"ok": true, "ready": true}
         |  {"ok": true, "device": "mps" | "cuda" | "cpu", "shape": [N, D], "b64": "<base64 float32 bytes>"}
         |  {"ok": false, "fatal": true|false, "error": "..."}

This module imports only the standard library at the top (torch / sentence-transformers / numpy load
lazily inside the child process on the first request), mirroring omniseek.asr_worker.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from typing import Optional

from omniseek import where

MODEL_PATH = str(where.models() / "qwen3-embedding-0.6b")
DIM = 1024
# How often the worker checks that its parent is still alive (seconds). Mirrors asr_worker.PARENT_POLL_S.
PARENT_POLL_S = 2.0

# Token-length LADDER every forward on MPS is padded up to (bounds MPSGraph per-shape cache in MALLOC_SMALL).
# Same ladder and derivation as embed.py (2026-10-08/10-11 readings: cosine min 0.99989 over 40 docs).
_LEN_LADDER = (16, 32, 64, 128, 256, 384, 512, 768, 1024, 1536, 2048)
_LEN_STEP_PAST_LADDER = 1024
_PAD_SUPPORTED: Optional[bool] = None

# 8 MiB forward-buffer cap under torch MPS allocator's 10 MiB large-heap line (prevents 1 GiB heap spikes).
_MPS_BUF_CAP = 8 << 20
_FWD_TOKENS: Optional[int] = None
_ATTN_IMPL = "omniseek_bounded_sdpa"

_model = None


def _log(msg: str) -> None:
    sys.stderr.write(f"embed worker {os.getpid()}: {msg}\n")
    sys.stderr.flush()


def _bucket_len(n: int, cap: Optional[int] = None) -> int:
    n = max(int(n), 1)
    for rung in _LEN_LADDER:
        if n <= rung:
            out = rung
            break
    else:
        out = -(-n // _LEN_STEP_PAST_LADDER) * _LEN_STEP_PAST_LADDER
    if cap:
        out = min(out, int(cap))
    return out


def _token_lens(m, texts: list[str]) -> list[int]:
    return [len(ids) for ids in m.tokenizer(texts, add_special_tokens=True)["input_ids"]]


def _token_groups(lens: list[int], budget: Optional[int], cap: Optional[int] = None) -> list[list[int]]:
    order = sorted(range(len(lens)), key=lambda i: lens[i])
    if not budget:
        return [order] if order else []
    groups: list[list[int]] = []
    cur: list[int] = []
    for i in order:
        rung = _bucket_len(min(lens[i], cap) if cap else lens[i], cap)
        if cur and (len(cur) + 1) * rung > budget:
            groups.append(cur)
            cur = []
        cur.append(i)
    if cur:
        groups.append(cur)
    return groups


def _pad_kwargs(m, texts: list[str], longest: Optional[int] = None) -> dict:
    if _PAD_SUPPORTED is False:
        return {}
    try:
        cap = getattr(m, "max_seq_length", None)
        if longest is None:
            longest = max(_token_lens(m, texts))
        if cap:
            longest = min(longest, int(cap))
        return {"processing_kwargs": {"text": {"padding": "max_length",
                                               "max_length": _bucket_len(longest, cap)}}}
    except Exception as exc:  # noqa: BLE001
        _log(f"length padding skipped ({exc})")
        return {}


def _forward_one(m, texts: list[str], longest: Optional[int] = None):
    global _PAD_SUPPORTED
    kw = _pad_kwargs(m, texts, longest)
    if kw:
        try:
            v = m.encode(texts, batch_size=8, normalize_embeddings=True, show_progress_bar=False, **kw)
            _PAD_SUPPORTED = True
            return v
        except TypeError as exc:
            if _PAD_SUPPORTED or "keyword" not in str(exc):
                raise
            _PAD_SUPPORTED = False
            _log(f"sentence-transformers rejects processing_kwargs ({exc}); running unpadded")
    return m.encode(texts, batch_size=8, normalize_embeddings=True, show_progress_bar=False)


def _forward(m, texts: list[str]):
    import numpy as np
    if not _FWD_TOKENS or len(texts) < 2:
        return _forward_one(m, texts)
    try:
        lens = _token_lens(m, texts)
    except Exception as exc:  # noqa: BLE001
        _log(f"token count skipped ({exc})")
        return _forward_one(m, texts)
    cap = getattr(m, "max_seq_length", None)
    groups = _token_groups(lens, _FWD_TOKENS, cap)
    if len(groups) == 1:
        return _forward_one(m, texts, max(lens))
    out = None
    for g in groups:
        v = np.asarray(_forward_one(m, [texts[i] for i in g], max(lens[i] for i in g)))
        if out is None:
            out = np.empty((len(texts),) + v.shape[1:], dtype=v.dtype)
        out[g] = v
    return out


def _row_steps(module, rows: int) -> None:
    inner = module.forward

    def forward(x):
        if x.dim() < 2 or x.numel() // x.shape[-1] <= rows:
            return inner(x)
        import torch
        flat = x.reshape(-1, x.shape[-1])
        out = torch.cat([inner(flat[s:s + rows]) for s in range(0, flat.shape[0], rows)])
        return out.reshape(*x.shape[:-1], out.shape[-1])

    module.forward = forward


def _bounded_attention(module, query, key, value, attention_mask, dropout: float = 0.0,
                       scaling: Optional[float] = None, is_causal: Optional[bool] = None, **kwargs):
    from transformers.integrations.sdpa_attention import repeat_kv, sdpa_attention_forward
    import torch

    bsz, heads, q_len = query.shape[0], query.shape[1], query.shape[2]
    k_len = key.shape[2]
    rows = max(1, _MPS_BUF_CAP // max(1, bsz * heads * k_len * query.element_size()))
    if q_len <= rows:
        return sdpa_attention_forward(module, query, key, value, attention_mask, dropout=dropout,
                                      scaling=scaling, is_causal=is_causal, **kwargs)
    groups = getattr(module, "num_key_value_groups", 1)
    if groups > 1:
        key = repeat_kv(key, groups)
        value = repeat_kv(value, groups)
    causal = is_causal if is_causal is not None else getattr(module, "is_causal", True)
    outs = []
    for s in range(0, q_len, rows):
        e = min(s + rows, q_len)
        if attention_mask is not None:
            mask = attention_mask if attention_mask.shape[-2] == 1 else attention_mask[:, :, s:e, :]
        elif causal:
            at = torch.arange(s, e, device=query.device)[:, None]
            mask = torch.arange(k_len, device=query.device)[None, :] <= at
        else:
            mask = None
        outs.append(torch.nn.functional.scaled_dot_product_attention(
            query[:, :, s:e], key, value, attn_mask=mask, dropout_p=dropout, scale=scaling,
            is_causal=False))
    return torch.cat(outs, dim=2).transpose(1, 2).contiguous(), None


def _bound_forward_buffers(m) -> None:
    global _FWD_TOKENS
    try:
        if getattr(getattr(m, "device", None), "type", None) != "mps":
            return
        from transformers import AttentionInterface
        from transformers.masking_utils import ALL_MASK_ATTENTION_FUNCTIONS, sdpa_mask
        inner = m[0].auto_model
        cfg = inner.config
        if getattr(cfg, "_attn_implementation", None) != "sdpa":
            return
        elem = next(inner.parameters()).element_size()
        heads = cfg.num_attention_heads
        head_dim = getattr(cfg, "head_dim", None) or cfg.hidden_size // heads
        width = max(cfg.hidden_size * 4, heads * head_dim * elem)
        tokens = max(1, _MPS_BUF_CAP // width)
        mlp_rows = max(1, _MPS_BUF_CAP // (cfg.intermediate_size * elem))
        norm_rows = max(1, _MPS_BUF_CAP // (head_dim * 4))
        layers = inner.layers
        AttentionInterface.register(_ATTN_IMPL, _bounded_attention)
        ALL_MASK_ATTENTION_FUNCTIONS.register(_ATTN_IMPL, sdpa_mask)
        inner.set_attn_implementation(_ATTN_IMPL)
        for layer in layers:
            _row_steps(layer.mlp, mlp_rows)
            for name in ("q_norm", "k_norm"):
                norm = getattr(layer.self_attn, name, None)
                if norm is not None:
                    _row_steps(norm, norm_rows)
        if not m.max_seq_length or m.max_seq_length > tokens:
            m.max_seq_length = tokens
        _FWD_TOKENS = tokens
        _log(f"forward buffers bounded ({tokens} tokens/fwd, MLP {mlp_rows})")
    except Exception as exc:  # noqa: BLE001
        _log(f"forward buffer bound not installed ({exc})")


def _release_device_cache(m) -> None:
    try:
        if getattr(getattr(m, "device", None), "type", None) != "mps":
            return
        import torch
        torch.mps.empty_cache()
    except Exception as exc:  # noqa: BLE001
        _log(f"mps empty_cache skipped ({exc})")


def _device() -> str:
    import torch
    if torch.cuda.is_available():
        return "cuda"
    return "mps" if torch.backends.mps.is_available() else "cpu"


def _for_a_processor(m):
    """The model on a computer without a GPU. In float32: it is stored in bfloat16, which most processors
    have no instructions for. On a quarter of the threads and behind everything else that runs: somebody is
    working at that computer, and what one search brings in, about 540 texts of up to 2000 characters, takes
    25 minutes on four threads and 50 on two (3.3 s and 6.4 s a full text on an i7-14700K, 2026-12-25)."""
    import torch
    torch.set_num_threads(max(1, (os.cpu_count() or 4) // 4))
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
            if not k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000):   # BELOW_NORMAL_PRIORITY_CLASS
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.nice(10)
    except OSError as exc:
        _log(f"runs at the usual priority ({exc})")
    return m.float()


def _load_model():
    global _model, _PAD_SUPPORTED
    if _model is not None:
        return _model
    t0 = time.monotonic()
    if not os.path.isdir(MODEL_PATH):
        raise FileNotFoundError(f"embedder weights not at {MODEL_PATH}")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from sentence_transformers import SentenceTransformer
    dev = _device()
    try:
        m = SentenceTransformer(MODEL_PATH, device=dev)
    except Exception as exc:  # noqa: BLE001
        if dev == "cpu":
            raise
        _log(f"{dev} load failed ({exc}) -> trying cpu")
        dev = "cpu"
        m = SentenceTransformer(MODEL_PATH, device=dev)
    if dev == "cpu":
        m = _for_a_processor(m)
    if dev != "mps":
        _PAD_SUPPORTED = False   # the ladder bounds a cache of MPS; elsewhere it only makes the input longer
    _bound_forward_buffers(m)
    _model = m
    _log(f"model ready on {dev} in {time.monotonic() - t0:.1f}s")
    return _model


def _watch_parent(parent: int) -> None:
    while True:
        time.sleep(PARENT_POLL_S)
        if os.getppid() != parent:
            _log("parent gone; exiting")
            os._exit(3)


def main() -> int:
    # Answer channel on original stdout; redirect fd 1 and sys.stdout to stderr so library prints
    # never corrupt the JSON-lines protocol.
    chan = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    threading.Thread(target=_watch_parent, args=(os.getppid(),), name="embed-parent-watch",
                     daemon=True).start()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        op = req.get("op")
        if op == "warm":
            try:
                _load_model()
                out = {"ok": True, "ready": True}
            except Exception as exc:  # noqa: BLE001
                out = {"ok": False, "fatal": True, "error": f"{type(exc).__name__}: {exc}"}
        elif op == "encode":
            texts = req.get("texts") or []
            try:
                m = _load_model()
            except Exception as exc:  # noqa: BLE001
                out = {"ok": False, "fatal": True, "error": f"{type(exc).__name__}: {exc}"}
            else:
                try:
                    import numpy as np
                    v = np.asarray(_forward(m, texts), dtype=np.float32)
                    _release_device_cache(m)
                    out = {
                        "ok": True,
                        "device": m.device.type,
                        "shape": list(v.shape),
                        "b64": base64.b64encode(v.tobytes()).decode("ascii"),
                    }
                except Exception as exc:  # noqa: BLE001
                    out = {"ok": False, "fatal": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            out = {"ok": False, "fatal": False, "error": f"unknown op: {op!r}"}
        chan.write(json.dumps(out) + "\n")
        chan.flush()
    _log("stdin closed; exiting")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
