"""Optional-dependency import helper: turn a missing EXTRA into a clear, actionable message
instead of a raw ImportError / ModuleNotFoundError.

The lean core install (`pip install -e .`) is Apache-clean and omits the heavy / AGPL / walled
deps (see pyproject [project.optional-dependencies]). A feature whose extra is absent should fail
OPEN with "install omniseek[<extra>]" the FIRST TIME a deployer actually calls it — never on
server import (so the engine always boots). Call this at the lazy import site inside the feature."""
from __future__ import annotations

import importlib
import importlib.util
import os
import platform
import shutil
import sys
from types import ModuleType
from typing import Optional

# One import per extra that says the extra is installed, in pyproject order (the boot line's
# "installed / not installed" list reads the same table).
EXTRA_MODULES = {
    "pdf": "pymupdf",
    "asr": "funasr",
    "recall": "sentence_transformers",
    "ocr": "rapidocr_onnxruntime",
    "walled": "patchright.sync_api",
}
# What each one adds, for a person (the boot line and `omniseek doctor`).
EXTRA_GIVES = {
    "pdf": "PDF reading",
    "asr": "audio transcription",
    "recall": "semantic recall",
    "ocr": "OCR",
    "walled": "logged-in browser sources",
}


def extra_installed(extra: str, probe=importlib.util.find_spec) -> bool:
    try:
        return probe(EXTRA_MODULES[extra]) is not None
    except Exception:  # noqa: BLE001: a missing parent package raises instead of returning None
        return False


def has_cuda_gpu() -> bool:
    """Cheap, side-effect-free NVIDIA presence check (no torch needed: it may be what is missing)."""
    return bool(shutil.which("nvidia-smi")) or os.path.exists("/proc/driver/nvidia/version")


# uv installs with the newest Python it knows (3.15 in 2026-12). These extras need compiled packages whose ready-made
# builds come months after a new Python; 3.12 is the newest one that has all of them on Windows, macOS and Linux
# (resolved for each on 2026-12-24).
COMPILED = ("asr", "recall", "ocr")
COMPILED_PYTHON = (3, 12)


def needs_python(extras, running=None) -> str:
    """The Python version to name when installing ``extras``, or "" when the one running will do."""
    if set(extras).isdisjoint(COMPILED) or tuple(running or sys.version_info)[:2] <= COMPILED_PYTHON:
        return ""
    return ".".join(map(str, COMPILED_PYTHON))


def uv_install(extra: str = "", system: Optional[str] = None, cuda: Optional[bool] = None,
               probe=importlib.util.find_spec, flags: str = "") -> str:
    """The `uv tool install` command that adds ``extra`` ("": nothing new) and keeps what is already
    there. A second `uv tool install` re-creates the tool's environment from that command alone (uv docs,
    Tools, "Upgrading tools": "re-created entirely via subsequent `uv tool install` operations"), so the
    command names every extra already installed plus the new one, and for asr torch again (the
    extra leaves torch out, see asr.py). Linux picks the torch build with uv's --torch-backend (cpu
    without an NVIDIA GPU, auto with one); macOS and Windows need no flag."""
    extras = [e for e in EXTRA_MODULES if e == extra or extra_installed(e, probe)]
    python = "" if "--python" in flags else needs_python(extras)
    cmd = " ".join(filter(None, ("uv tool install", flags, f"--python {python}" if python else "",
                                 f'"omniseek[{",".join(extras)}]"' if extras else "omniseek")))
    if "asr" in extras:
        cmd += " --with torch --with torchaudio"
        if (system or platform.system()).lower() == "linux":
            cuda = has_cuda_gpu() if cuda is None else cuda
            cmd += " --torch-backend auto" if cuda else " --torch-backend cpu"
    return cmd


def install_hint(extra: str) -> str:
    """How to add an extra, in the words the install guide uses. The uv command comes first: a tool
    installed with `uv tool install` has no pip of its own on PATH, so a pip line cannot reach it.
    The pip line stays as the second way, for an install made with pip (pip adds to what is there)."""
    return f"{uv_install(extra)}, or with pip{pip_where(extra)}: pip install 'omniseek[{extra}]'"


def pip_where(extra: str) -> str:
    """pip installs into the Python that runs it, so a Python too new for the extra has to be said."""
    python = needs_python((extra,))
    return f" (in a Python {python} environment)" if python else ""


def require(module_name: str, extra: str) -> ModuleType:
    try:
        return importlib.import_module(module_name)
    except ImportError as exc:
        raise RuntimeError(
            f"this feature needs the optional '{extra}' dependencies (missing "
            f"'{module_name}'): {install_hint(extra)}") from exc
