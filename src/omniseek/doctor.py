"""``omniseek doctor``: what works on this computer, and what to do about the rest.

Every line is something that was really run. The compiled parts of the standard library are imported, each
installed extra is imported in a process of its own, and each registration an AI app holds is started, asked
for a page and asked to search, the way that app would. A version number or a config read back would say none
of it: a Python without ``_socket`` installs without an error, and an app's registration looks right until
the program it names has moved.

Nothing is repaired here. A FAIL carries the exact thing to do, and the person decides.

The top of this module imports only what a damaged Python still has; the rest is imported after that check.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import sys

USAGE = """\
usage: omniseek doctor [--json]
       omniseek doctor --sources [options]     see `omniseek doctor --sources --help`

Checks this install by running it: Python, the data folder, the proxy, the installed extras, and every
AI app it is connected to (each registration is started, reads a page and searches). Changes nothing.

  ok    works
  note  works without it; the line under it says how to get it
  FAIL  broken; the lines under it say what to do. The exit code is 1 when there is any

  --json     the same as one JSON document
  --sources  ask every source, one by one, whether it answers from this computer"""

# Compiled parts of the standard library that the engine needs. A Python can come without some of them: a
# download cut short (uv, Windows, 2026-12: every .pyd but two was gone and the install reported success),
# an antivirus that removed one, a self-built Python without the headers.
STDLIB = ("_socket", "select", "unicodedata", "_ssl", "_hashlib", "_ctypes", "_sqlite3", "pyexpat", "zlib")

# What each extra really imports when it is used; the first name alone only says that it was asked for.
EXTRA_IMPORTS = {
    "pdf": ("pymupdf",),
    "asr": ("torch", "torchaudio", "funasr", "imageio_ffmpeg"),
    "recall": ("sentence_transformers",),
    "ocr": ("rapidocr_onnxruntime",),
    "walled": ("patchright.sync_api",),
}
IMPORT_S = 180   # torch on a cold disk
CALL_S = 150     # one broad search with nothing cached

# Two free keys that many sources share. Terms: help.openalex.org/api-reference/authentication and
# semanticscholar.org/product/api, both read 2026-12-24.
KEYS = (   # (credential file, the variable that serves as well, what it is like without, where to get one)
    ("openalex", "OPENALEX_API_KEY",
     "OpenAlex has no key: paper searches and citation maps live on a tenth of the free daily budget, and the "
     "AI labs' paper feeds stay out of the broad search", "https://openalex.org/settings/api-key"),
    ("semantic_scholar", "S2_API_KEY",
     "Semantic Scholar has no key: it answers from a pool that everybody without one shares, and often refuses",
     "https://www.semanticscholar.org/product/api#api-key-form"),
)

# Broad on purpose, and Chinese on purpose: a registration that garbles text shows it here.
QUERY = "开源大模型 评测"


# ── the Python under it ──────────────────────────────────────────────────────────────────────────────


def missing_stdlib() -> "list[str]":
    """The compiled parts of the standard library this Python cannot import."""
    lost = []
    for name in (*STDLIB, *(("_overlapped",) if os.name == "nt" else ())):
        try:
            importlib.import_module(name)
        except ImportError:
            lost.append(name)
    return lost


def _optdep():
    """The engine's table of extras, loaded by its path: importing it by name would run the package above it,
    which is the whole engine."""
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location("omniseek_optdep", os.path.join(os.path.dirname(__file__), "core", "_optdep.py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _by_uv() -> bool:
    """Whether `uv tool install` made this environment."""
    return os.path.isfile(os.path.join(sys.prefix, "uv-receipt.toml"))


def _install(flags: str = "", extra: str = "") -> str:
    """The command that installs this again (with one more ``extra``) and keeps the extras that are here."""
    if _by_uv() or flags:
        return _optdep().uv_install(extra, flags=flags)
    package = f"omniseek[{extra}]" if extra else "omniseek"
    return f'{_python()} -m pip install {"" if extra else "--force-reinstall "}"{package}"'


def _python() -> str:
    """This Python, the way a command line begins with it: PowerShell, which a Windows terminal opens with, runs
    a quoted path only after an ampersand."""
    return f'{"& " if os.name == "nt" else ""}"{sys.executable}"'


def _recall_model_todo() -> "list[str]":
    """How to get the model of the ``recall`` extra, which no install brings; [] when it is here."""
    from omniseek.embed_worker import MODEL_PATH

    if os.path.isdir(MODEL_PATH):
        return []
    return ["To get it (1.2 GB), then restart your app:",
            f"{_python()} -c \"from huggingface_hub import snapshot_download as get; "
            f"get('Qwen/Qwen3-Embedding-0.6B', local_dir=r'{MODEL_PATH}')\""]


def _python_todo(lost: "list[str]") -> "list[str]":
    """What to do about a Python that lost parts of its standard library."""
    other = "3.13" if sys.version_info[:2] == (3, 12) else "3.12"
    from_uv = re.match(r"cpython-(\d+\.\d+(?:\.\d+)?)", os.path.basename(sys.base_prefix.rstrip("\\/")))
    if not from_uv:
        return ["Install it with a Python that uv brings along (https://docs.astral.sh/uv/):",
                "  " + _install(f"--reinstall --managed-python --python {other}")]
    return ["Its download was cut short, or an antivirus removed files from it. Fetch it again:",
            f"  uv python install --reinstall {from_uv[1]}",
            "If `omniseek doctor` still says the same after that, use another Python:",
            "  " + _install(f"--reinstall --python {other}")]


def broken_python(lost: "list[str]") -> str:
    """The same as a message, for a server that could not start."""
    return "\n".join([f"The Python it runs on lacks parts of its own standard library: {', '.join(lost)} "
                      f"({sys.base_prefix}).", *_python_todo(lost)])


# ── the report ───────────────────────────────────────────────────────────────────────────────────────


class Report:
    """The lines as they come. With ``quiet`` they are only collected, for one JSON document at the end."""

    def __init__(self, quiet: bool = False) -> None:
        self.quiet = quiet
        self.rows: "list[dict]" = []

    def _add(self, level: str, check: str, text: str, todo: "tuple[str, ...]") -> None:
        self.rows.append({"check": check, "level": level, "text": text, "todo": list(todo)})
        if not self.quiet:
            print(f"{'FAIL' if level == 'fail' else level:<5} {text}")
            for line in todo:
                print(f"      {line}")
            sys.stdout.flush()

    def ok(self, check: str, text: str, *todo: str) -> None:
        self._add("ok", check, text, todo)

    def note(self, check: str, text: str, *todo: str) -> None:
        self._add("note", check, text, todo)

    def fail(self, check: str, text: str, *todo: str) -> None:
        self._add("fail", check, text, todo)

    def failed(self) -> int:
        return sum(row["level"] == "fail" for row in self.rows)


# ── this computer ────────────────────────────────────────────────────────────────────────────────────


def _check_folder(report: Report) -> None:
    import tempfile
    from pathlib import Path

    from omniseek import where

    root = where.root()
    try:
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=root):
            pass
        report.ok("folder", f"Data folder {root}")
    except OSError as exc:
        report.fail("folder", f"Cannot write to {root} ({exc.strerror or exc}): the index, the watches and the keys "
                              "live there", "Give your user the right to write there.")
    settings = Path(os.environ.get("OMNISEEK_PROFILE_PATH") or where.profile_json())
    if settings.is_file():
        try:
            if not isinstance(json.loads(settings.read_bytes()), dict):
                raise ValueError("it is not one JSON object")
            report.ok("settings", f"Settings {settings}")
        except (OSError, ValueError) as exc:
            report.fail("settings", f"{settings} cannot be read ({exc}), so none of its settings count",
                        "Correct that place, or move the file away to go back to the defaults.")


def _check_keys(report: Report) -> None:
    from omniseek import keys, where

    files = sorted(where.credentials().glob("*.json"))
    tried = keys.check_elsewhere() if files else []
    if any(row["works"] for row in tried):
        report.ok("keys", f"Keys that work: {', '.join(row['key'] for row in tried if row['works'])}")
    for row in tried:
        if row["works"] is None:
            report.note("keys", f"The {row['key']} key could not be tried just now", row["said"])
        elif not row["works"]:
            report.fail("keys", f"The {row['key']} key is refused", row["said"],
                        f"To save another one: omniseek key {row['key']}")
    for file in files:
        try:
            json.loads(file.read_bytes())
        except (OSError, ValueError) as exc:
            report.fail("keys", f"{file} cannot be read ({exc}), so what it holds does not count",
                        f"Correct that place, or save the key again: omniseek key {file.stem}")
    for file in sorted(where.credentials().glob("*.json.txt")):   # what Notepad makes of "openalex.json"
        report.fail("keys", f"{file} does not count: its name ends in .txt", f"Rename it to {file.stem}")
    for name, variable, text, address in KEYS:
        if not ((where.credentials() / f"{name}.json").is_file() or os.environ.get(variable)):
            report.note("keys", text, f"A free key: {address}", f"To save it: omniseek key {name}")


def _plain(proxy: str) -> str:
    """A proxy address without the login it may hold."""
    from urllib.parse import urlsplit

    parts = urlsplit(proxy if "://" in proxy else "http://" + proxy)
    return f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")


def _pac() -> str:
    """The address of the script the system takes its proxy from, or ""."""
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
                return str(winreg.QueryValueEx(key, "AutoConfigURL")[0]).strip()
        except OSError:
            return ""
    if sys.platform == "darwin":
        import subprocess
        try:
            said = subprocess.run(["scutil", "--proxy"], capture_output=True, timeout=10).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.TimeoutExpired):
            return ""
        address = re.search(r"ProxyAutoConfigURLString : (\S+)", said)
        return address[1] if address and "ProxyAutoConfigEnable : 1" in said else ""
    return ""


def _no_answer(proxy: str) -> str:
    """Why nothing can be reached at a proxy's address, or ""."""
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(_plain(proxy))
    try:
        socket.create_connection((parts.hostname or "", parts.port or {"http": 80, "https": 443}.get(parts.scheme, 1080)),
                                 5).close()
        return ""
    except (OSError, ValueError) as exc:
        return str(exc)


def _check_proxy(report: Report) -> None:
    from urllib.request import getproxies

    found = sorted({value.strip() for kind, value in getproxies().items()
                    if kind in ("http", "https", "all") and value.strip()})
    for proxy in found:
        silent = _no_answer(proxy)
        if silent:
            report.fail("proxy", f"Requests go through the proxy {_plain(proxy)}, and nothing answers there ({silent})",
                        "Start the proxy program, or switch the proxy off (the system's network settings, or the "
                        "HTTP_PROXY, HTTPS_PROXY and ALL_PROXY variables).")
        else:
            report.ok("proxy", f"Requests go through the proxy {_plain(proxy)}")
    pac = "" if found else _pac()
    if pac:
        report.note("proxy", f"The system takes its proxy from a script ({pac}), which is not read here",
                    "If sources time out: set HTTPS_PROXY to the proxy's address, then run `omniseek setup` again.")


def _check_extras(report: Report) -> None:
    import subprocess
    import time

    optdep = _optdep()
    here = [extra for extra in EXTRA_IMPORTS if optdep.extra_installed(extra)]
    # -P: a file named torch.py in the folder this is run from must not be what gets imported.
    running = {extra: subprocess.Popen([sys.executable, "-P", "-c", "import " + ", ".join(EXTRA_IMPORTS[extra])],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
               for extra in here}
    until = time.monotonic() + IMPORT_S
    for extra, process in running.items():
        gives = optdep.EXTRA_GIVES[extra]
        try:
            said = process.communicate(timeout=max(1.0, until - time.monotonic()))[1].decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            process.kill()
            report.fail("extras", f"{gives}: importing it took more than {IMPORT_S} s", _install("--reinstall"))
            continue
        if not process.returncode:
            if extra == "recall" and (todo := _recall_model_todo()):
                report.note("extras", f"{gives}: installed, but its model is not here; until it is, what was found "
                                      "before is searched by words alone", *todo)
            else:
                report.ok("extras", f"{gives}: imports")
            continue
        reason = next((line.strip() for line in reversed(said.splitlines()) if line.strip()), "no message")
        if "DLL load failed" in reason:
            report.fail("extras", f"{gives}: {reason}",
                        "Install Microsoft's C++ runtime, then run this again: "
                        "https://aka.ms/vs/17/release/vc_redist.x64.exe")
        else:
            report.fail("extras", f"{gives}: {reason}", _install("--reinstall" if _by_uv() else "", extra))
    absent = [extra for extra in EXTRA_IMPORTS if extra not in here]
    if absent:
        report.note("extras", "Not installed, one command each:" if len(absent) > 1 else "Not installed:",
                    *(f"{optdep.EXTRA_GIVES[extra] + ':':<27}{_install(extra=extra)}" for extra in absent),
                    *(["(for several, name them together: \"omniseek[pdf,ocr]\")"] if len(absent) > 1 else []))
    if "walled" in here:
        import socket

        from omniseek import where
        try:
            socket.create_connection(("127.0.0.1", 9222), 2).close()
            report.ok("browser", "A browser listens on 127.0.0.1:9222 for the sources that need your login")
        except OSError:
            report.note("browser", "No browser listens on 127.0.0.1:9222; the sources that need your login read "
                                   "through one", f"How to start it: {where.LOGIN_GUIDE}")


# ── the apps ─────────────────────────────────────────────────────────────────────────────────────────


def _registrations(report: Report) -> "list[dict]":
    """What the apps on this computer would start, one row per distinct way of starting it."""
    import shutil

    from omniseek import clients

    own, own_args = clients.installed_command()
    rows: "dict[tuple, dict]" = {}
    for app in clients.APPS:
        if not app.found():
            continue
        renew = f"omniseek setup {app.key}"
        try:
            held = [(app.label, app.entry())]
            held += [(f"{app.label} in the folder {folder}", entry) for folder, entry in app.folders().items()]
        except clients.Refused as exc:
            report.fail(app.key, f"{app.label}: {exc}", "Correct the file, then: " + renew)
            continue
        held = [(label, entry) for label, entry in held if entry]
        if not held:
            report.note(app.key, f"{app.label} is on this computer and not connected", renew)
        for label, entry in held:
            if entry.get("url"):
                report.ok(app.key, f"{label}: uses the shared service at {entry['url']} (not checked from here)")
                continue
            command = str(entry.get("command") or "")
            args = [str(a) for a in entry.get("args") or []]
            program = shutil.which(command)
            if not program:
                report.fail(app.key, f"{label}: starts {command or 'nothing'}, which is not there", renew)
                continue
            if not os.path.isabs(command):
                report.note(app.key, f"{label}: starts {command!r} by name; an app opened from the Dock or the Start "
                                     "menu may not find it", renew + "   (writes the full path)")
            elif os.path.normcase(os.path.realpath(command)) != os.path.normcase(os.path.realpath(own)):
                report.note(app.key, f"{label}: starts another copy, {command}; this one is {own}",
                            renew + "   (to use this one)")
            env = {k: str(v) for k, v in (entry.get("env") or {}).items()}
            row = rows.setdefault((program, *args, *sorted(env.items())),
                                  {"command": program, "args": args, "env": env, "used_by": []})
            row["used_by"].append((label, app, entry))
    if not rows:
        rows[()] = {"command": own, "args": own_args, "used_by": [],
                    "env": clients.entry_for(clients.APPS[2], None, own, own_args, "")["env"]}
    return list(rows.values())


def _check_start_limits(report: Report, row: dict, took: float) -> None:
    """Whether each app waits long enough for this start. The first start after an install compiles every
    module, so a slow one is measured a second time before it counts."""
    from omniseek import stdio_client

    again = None
    for label, app, entry in row["used_by"]:
        limit = app.start_limit(entry)
        if limit is None or took <= limit:
            continue
        if again is None:
            with stdio_client.Session(row["command"], row["args"], row["env"]) as server:
                again = server.started_s
        if again > limit:
            report.fail("start", f"{label} gives up after {limit:g} s, and it takes {again:.1f} s to start here",
                        *app.longer_start())


def _check_page(report: Report, server, row: dict) -> bool:
    from omniseek import clients

    refused = clients.read_a_page(server)
    if not refused:
        report.ok("page", "  read https://example.com/")
        return True
    todo = ["Open https://example.com/ in a browser on this computer. If that works, please report this output."]
    proxy, held = clients.shell_proxy()
    written = {k: v for k, v in row["env"].items() if k.lower() in ("http_proxy", "https_proxy", "all_proxy") and v}
    dead = [k for k, v in written.items() if _no_answer(v)]
    if dead:
        todo = [f"The registration names a proxy in {', '.join(dead)}, {_plain(written[dead[0]])}, and nothing answers "
                "there. Start the proxy program, or take the line out of the registration."]
    elif (proxy or held) and not written:
        todo = ["This terminal uses a proxy that the registration does not pass on:",
                "  omniseek setup" if proxy else "  add HTTPS_PROXY to the registration (setup leaves out an address "
                                                "that holds a login)"]
    elif not written and _pac():
        todo = ["The system takes its proxy from a script, which is not read. Set HTTPS_PROXY to the proxy's "
                "address, then run: omniseek setup"]
    report.fail("page", f"  could not read https://example.com/: {refused}", *todo)
    return False


def _each(found: dict, most: int = 6) -> "list[str]":
    """One line per source of {name: why}, a long reason cut between two words."""
    from textwrap import shorten

    lines = []
    for name, why in list(found.items())[:most]:
        why = "HTTP 429, asked too often; it answers again later" if why == "HTTP 429" else str(why or "")
        lines.append("  " + (f"{name}: {shorten(why, 160, placeholder=' ...')}" if why else name))
    return lines + ([f"  and {len(found) - most} more"] if len(found) > most else [])


def _check_search(report: Report, server) -> None:
    answer = server.call("omniseek_search", {"query": QUERY, "staleness": "fresh"}, CALL_S)
    if answer.get("query") != QUERY:
        report.fail("search", "  the server received Chinese text garbled", "omniseek setup   (it sets UTF-8)")
        return
    meta = answer.get("_meta") or {}
    found = len(answer.get("documents") or [])
    failed = {**(meta.get("errored") or {}), **(meta.get("failed") or {})}
    # Still in a line of our own when the search ended: late, not broken.
    waiting = [name for name, held in (meta.get("held") or {}).items() if held.get("why") == "no time left"]
    late = len(meta.get("timed_out") or []) + len(waiting)
    text = (f"  asked {meta.get('searched') or 0} sources one question in Chinese: {found} documents in "
            f"{meta.get('elapsed_s') or 0:.0f} s"
            + (f"; {late} had no time to answer, which is usual for a first search" if late else ""))
    if found:
        report.ok("search", text)
    else:
        report.fail("search", text, "The page above was read, so this may pass: run it again. If it stays, please "
                                    "report this output.")
    if failed:
        report.note("search", f"  {len(failed)} could not answer:", *_each(failed))
    if meta.get("no_key"):
        report.note("search", f"  not asked, for want of a free key: {', '.join(meta['no_key'])}",
                    "  `omniseek key` says where to get each one, and saves it")


def _converse(report: Report, row: dict, search: bool) -> None:
    """Start one registration the way its apps do, and use it. ``search``: with a whole search as well."""
    from omniseek import stdio_client

    users = " and ".join(label for label, _app, _entry in row["used_by"]) or "This install"
    renew = [f"omniseek setup {app.key}" for _label, app, _entry in row["used_by"]][:1] or [_install("--reinstall")]
    try:
        with stdio_client.Session(row["command"], row["args"], row["env"]) as server:
            tools = server.tools()
            sources = server.call("omniseek_sources", {}, 60)
            version = (server.server.get("serverInfo") or {}).get("version") or "?"
            report.ok("start", f"{users}: version {version} started in {server.started_s:.1f} s with {len(tools)} "
                               f"tools and {sources.get('count')} sources")
            if sources.get("failed_to_load"):
                lost = sources["failed_to_load"]
                report.fail("sources", f"  {len(lost)} more sources did not load:", *_each(lost), _install("--reinstall"))
            _check_start_limits(report, row, server.started_s)
            if _check_page(report, server, row) and search:
                _check_search(report, server)
    except stdio_client.Problem as exc:
        report.fail("start", f"{users}: {exc}", *renew)


# ── the command ──────────────────────────────────────────────────────────────────────────────────────


def _run(report: Report) -> None:
    lost = missing_stdlib()
    if lost:
        report.fail("python", f"This Python lacks parts of its own standard library: {', '.join(lost)} "
                              f"({sys.base_prefix})", *_python_todo(lost))
        return   # nothing below can be trusted, and most of it cannot run
    from omniseek import __version__, clients

    report.ok("python", f"Python {sys.version.split()[0]} with every part of its standard library, {sys.base_prefix}")
    unfit = clients.unfit()
    if unfit:
        report.fail("install", unfit.split("\n", 1)[0], *unfit.split("\n")[1:])
    else:
        report.ok("install", f"OmniSeek {__version__}, {clients.installed_command()[0]}")
    _check_folder(report)
    _check_keys(report)
    _check_proxy(report)
    _check_extras(report)
    rows = _registrations(report)
    if not report.quiet:
        print("\nStarting it the way your apps do; the first search on a computer can take a minute ...", flush=True)
    searched = set()
    for row in rows:   # the same program under two apps differs in its settings, not in what it can find
        _converse(report, row, search=row["command"] not in searched)
        searched.add(row["command"])


def main(argv: "list[str]") -> int:
    if "--sources" in argv:
        lost = missing_stdlib()
        if lost:
            print(broken_python(lost), file=sys.stderr)
            return 1
        from omniseek import source_health
        return source_health.main([a for a in argv if a != "--sources"])
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return 0
    unknown = [a for a in argv if a != "--json"]
    if unknown:
        print(f"omniseek doctor does not know {unknown[0]!r}\n\n{USAGE}", file=sys.stderr)
        return 2
    report = Report(quiet="--json" in argv)
    _run(report)
    failed = report.failed()
    if report.quiet:
        print(json.dumps({"ok": not failed, "checks": report.rows}, indent=2))
    else:
        print("\nEverything works." if not failed else
              f"\n{failed} thing{'s' if failed > 1 else ''} to fix: the FAIL lines above say how.")
    return 1 if failed else 0
