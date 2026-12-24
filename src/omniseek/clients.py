"""``omniseek setup``: register this install in the AI apps on this computer, and prove it by starting it.

What goes wrong when a person does this by hand, and what is done about it here:

  - An app opened from the Dock or the Start menu does not see the shell's PATH: the absolute path is written.
  - PowerShell 5.1 drops the ``--`` and the quotes of the documented one-liners: nothing here passes a shell.
  - A Chinese or Japanese Windows starts Python in its own code page and the text arrives broken: every
    registration sets UTF-8.
  - Codex gives a server 10 seconds to start and 60 per call, and passes it none of the shell's proxy
    variables: longer limits and the proxy are written.
  - A copy that only runs from uvx's cache, or that a packaged Windows app installed for itself, is gone or
    invisible when the app wants it: it is refused, with the two commands that put it right.

A second run renews the registration and keeps what the user added to it. Files are changed in place only
after a copy was put beside them, and a file this module cannot read is left alone: the block to paste is
printed instead.

Standard library only, so that setup runs (and doctor reads the registrations) whatever the install lacks.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from omniseek import stdio_client, toolset

NAME = "omniseek"
UTF8_ENV = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
_PROXY = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
# Codex's own defaults are 10 and 60 s. A first start compiles every module (15 s on a busy laptop, 2026-12-24),
# and one call may download and transcribe a slice of a podcast.
CODEX_START_S = 60
CODEX_CALL_S = 600

USAGE = """\
usage: omniseek setup [app ...] [--toolset core|research|full] [--dry-run]

Registers this install in the AI apps on this computer and starts it once to prove that it works.

  app             claude (Claude Code), codex (Codex CLI, app and IDE extension), cursor;
                  none named: every one of them found here.
                  other: print the block to paste into any other app that takes MCP servers
  --toolset NAME  core      the 7 everyday tools (what a new registration gets)
                  research  core plus paper maps, people and institutions
                  full      all of them, the curator's too
                  Left out: a registration that is already there keeps the tools it has
  --dry-run       say what would be written, and write nothing"""

# Questions for anybody, answered with the tools a new registration gets.
TRY = (
    "What are people on Chinese forums saying about the Steam Deck? Link the posts.",
    "Find a YouTube tutorial on color grading in DaVinci Resolve and write down its steps from what is said in it.",
    "Watch Hacker News for posts about local LLMs. When I ask again, tell me only what is new.",
)


class Refused(Exception):
    """This cannot be done here; the text says why and what to do."""


# ── this install ─────────────────────────────────────────────────────────────────────────────────────


def installed_command() -> "tuple[str, list[str]]":
    """The command an app starts this install with, by absolute path."""
    script = Path(sys.argv[0])
    for path in (script, script.with_name(script.name + ".exe")):   # a Windows launcher drops its .exe here
        if path.suffix.lower() in ("", ".exe") and path.is_file():
            return str(path.absolute()), []
    return sys.executable, ["-m", "omniseek.cli"]


def unfit() -> str:
    """Why an app could not count on this copy, and what to do; "" when it can."""
    from omniseek import doctor

    lost = doctor.missing_stdlib()
    if lost:
        return doctor.broken_python(lost)
    if any(re.fullmatch(r"(archive|environments|builds)-v\d+", part) for part in Path(sys.prefix).parts):
        return ("This copy runs from uvx's cache, which uv may clear at any time. Install it first:\n"
                "  uv tool install omniseek\n  omniseek setup")
    held = re.search(r"[\\/]Packages[\\/]([^\\/]+)[\\/]LocalCache[\\/]", os.path.realpath(sys.prefix))
    if held:
        return (f"This copy was installed from inside a packaged Windows app ({held[1]}), and Windows keeps it where "
                "only that app can start it. In a terminal opened from the Start menu:\n"
                "  uv tool install --force omniseek\n  omniseek setup")
    return ""


def shell_proxy() -> "tuple[dict[str, str], bool]":
    """(the proxy variables of this shell, whether one was held back because it contains a login). An app
    may pass none of them on; a proxy set in the system's settings is read by the server itself."""
    found, held = {}, False
    for name, value in os.environ.items():
        if name.lower() in _PROXY and value.strip():
            if "@" in value and name.lower() != "no_proxy":
                held = True
            else:
                found[name] = value.strip()
    if all(name.lower() == "no_proxy" for name in found):
        found = {}   # exemptions from a proxy that is not there
    return found, held


# ── the files ────────────────────────────────────────────────────────────────────────────────────────


def _read(path: Path) -> "tuple[str, str]":
    """(text, line ending) of a config file; ("", "\\n") when it is not there."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except FileNotFoundError:
        return "", "\n"
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"{path} cannot be read ({exc})") from None
    return text.replace("\r\n", "\n"), "\r\n" if "\r\n" in text else "\n"


def _write(path: Path, text: str, ending: str) -> "Path | None":
    """Put ``text`` in place of the file in one step; returns the copy of what was there."""
    path = Path(os.path.realpath(path))   # a dotfile manager's link stays a link
    path.parent.mkdir(parents=True, exist_ok=True)
    kept = None
    if path.exists():
        kept = path.with_name(f"{path.name}.before-{NAME}-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, kept)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(text.replace("\n", ending).encode("utf-8"))
        if kept:
            shutil.copymode(kept, temporary)
        os.replace(temporary, path)
    except OSError as exc:
        Path(temporary).unlink(missing_ok=True)
        raise Refused(f"{path} cannot be written ({exc.strerror or exc})") from None
    return kept


def _table(text: str, path: Path) -> dict:
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as exc:
        raise Refused(f"{path} is not plain JSON ({exc})") from None
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise Refused(f"{path} does not look like this app's settings")
    return data


# ── the apps ─────────────────────────────────────────────────────────────────────────────────────────


class Cursor:
    key, label = "cursor", "Cursor"
    after = "Cursor: open Settings, MCP, and check that omniseek is on."

    def path(self) -> Path:
        return Path.home() / ".cursor" / "mcp.json"

    def found(self) -> bool:
        return self.path().parent.is_dir() or bool(shutil.which("cursor"))

    def entry(self) -> "dict | None":
        """The registration ``setup`` renews, None when there is none."""
        path = self.path()
        entry = _table(_read(path)[0], path).get("mcpServers", {}).get(NAME)
        return entry if isinstance(entry, dict) else None

    def folders(self) -> "dict[str, dict]":
        """{folder: the registration that holds in that folder only, and wins there}."""
        return {}

    def write(self, entry: dict) -> str:
        """Registers ``entry``; returns a line about where."""
        path = self.path()
        text, ending = _read(path)
        data = _table(text, path)
        data.setdefault("mcpServers", {})[NAME] = entry
        kept = _write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", ending)
        return str(path) + (f" (as it was before: {kept.name})" if kept else "")

    def block(self, entry: dict) -> str:
        return json.dumps({"mcpServers": {NAME: entry}}, indent=2, ensure_ascii=False)

    def start_limit(self, entry: dict) -> "float | None":
        """How many seconds the app gives a server to start, None when it does not say."""
        return None

    def longer_start(self) -> "tuple[str, ...]":
        """What to do when that is not enough."""
        return ()


class Claude(Cursor):
    key, label = "claude", "Claude Code"
    after = "Claude Code: start a new session."

    def path(self) -> Path:
        return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"

    def found(self) -> bool:
        return self.path().is_file() or bool(shutil.which("claude"))

    def folders(self) -> "dict[str, dict]":
        projects = _table(_read(self.path())[0], self.path()).get("projects")
        out = {}
        for folder, project in (projects.items() if isinstance(projects, dict) else ()):
            entry = (project.get("mcpServers") or {}).get(NAME) if isinstance(project, dict) else None
            if isinstance(entry, dict):   # what `claude mcp add` without --scope user writes
                out[folder] = entry
        return out

    def write(self, entry: dict) -> str:
        """Through Claude Code's own command where there is one: a running session writes this file too."""
        command = shutil.which("claude") or ""
        if command.lower().endswith((".cmd", ".bat")):
            # npm's shim: a batch file cuts an argument at "&" and loses the quotes of JSON. What it starts does not.
            command = str(Path(command).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe")
        if not os.path.isfile(command):
            return super().write(entry)
        old = self.entry()
        self._run(command, "remove", "--scope", "user", NAME, may_fail=True)
        try:
            self._add(command, entry)
        except Refused:
            if old:
                self._add(command, old)
            raise
        return f"{self.path()}, for every project"

    def start_limit(self, entry: dict) -> "float | None":
        try:
            return float(os.environ["MCP_TIMEOUT"]) / 1000
        except (KeyError, ValueError):
            return 30.0   # its default (code.claude.com/docs/en/mcp)

    def longer_start(self) -> "tuple[str, ...]":
        return ("Set the environment variable MCP_TIMEOUT to 120000 (milliseconds) and start Claude Code again.",)

    def _add(self, command: str, entry: dict) -> None:
        self._run(command, "add-json", "--scope", "user", NAME, json.dumps(entry, ensure_ascii=False))

    def _run(self, command: str, *args: str, may_fail: bool = False) -> None:
        try:
            done = subprocess.run([command, "mcp", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused(f"`claude mcp {args[0]}` did not run ({exc})") from None
        if done.returncode and not may_fail:
            said = (done.stderr or done.stdout).decode("utf-8", "replace").strip()
            raise Refused(f"`claude mcp {args[0]}` failed: {said[:300]}")


class Codex:
    key, label = "codex", "Codex"
    after = "Codex: restart it (the app and the IDE extension too)."

    def path(self) -> Path:
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"

    def found(self) -> bool:
        return self.path().parent.is_dir() or bool(shutil.which("codex"))

    @staticmethod
    def _load(text: str, path: Path) -> dict:
        import tomllib
        try:
            return tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise Refused(f"{path} is not valid TOML ({exc})") from None

    def entry(self) -> "dict | None":
        path = self.path()
        servers = self._load(_read(path)[0], path).get("mcp_servers")
        entry = servers.get(NAME) if isinstance(servers, dict) else None
        return entry if isinstance(entry, dict) else None

    def folders(self) -> "dict[str, dict]":
        return {}

    def start_limit(self, entry: dict) -> "float | None":
        limit = entry.get("startup_timeout_sec")
        return float(limit) if isinstance(limit, (int, float)) else 10.0

    def longer_start(self) -> "tuple[str, ...]":
        return (f"omniseek setup codex   (it writes startup_timeout_sec = {CODEX_START_S})",)

    def write(self, entry: dict) -> str:
        """Our tables are cut out of the text and written again at its end; every other line stays as the
        user wrote it, comments included, and the result is read back and compared before it is kept."""
        path = self.path()
        text, ending = _read(path)
        wanted = self._load(text, path)
        rest, ours = [], False
        for line in text.split("\n"):
            if line.lstrip().startswith("["):
                ours = self._header(line)[:2] == ["mcp_servers", NAME]
            if not ours:
                rest.append(line)
        head = "\n".join(rest).rstrip("\n")
        new = (head + "\n\n" if head else "") + self.block(entry) + "\n"
        wanted.setdefault("mcp_servers", {})[NAME] = entry
        if self._load(new, path) != wanted:
            raise Refused(f"{path} is written in a way this command does not change safely")
        kept = _write(path, new, ending)
        return str(path) + (f" (as it was before: {kept.name})" if kept else "")

    @staticmethod
    def _header(line: str) -> "list[str]":
        """["mcp_servers", "omniseek", "env"] for the line that opens that table; [] for any other line."""
        import tomllib
        try:
            table = tomllib.loads(line)
        except tomllib.TOMLDecodeError:
            return []
        path = []
        while table:
            table = table[0] if isinstance(table, list) else table
            name, table = next(iter(table.items()), ("", None))
            path.append(name)
        return path

    def block(self, entry: dict) -> str:
        return "\n".join(_toml_table(["mcp_servers", NAME], entry))


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise Refused(f"the registration holds a value this command cannot write ({value!r})")


def _toml_table(path: "list[str]", table: dict) -> "list[str]":
    lines = ["[" + ".".join(map(_toml_key, path)) + "]"]
    lines += [f"{_toml_key(k)} = {_toml_value(v)}" for k, v in table.items() if not isinstance(v, dict)]
    for key, value in table.items():
        if isinstance(value, dict):
            lines += ["", *_toml_table([*path, key], value)]
    return lines


APPS = (Claude(), Codex(), Cursor())


# ── setup ────────────────────────────────────────────────────────────────────────────────────────────


def _set_of(entry: dict) -> str:
    """The tool set a registration names, or ""."""
    args = [str(a) for a in entry.get("args") or []]
    for i, arg in enumerate(args):
        if arg.startswith("--toolset"):
            return arg.partition("=")[2] or "".join(args[i + 1:i + 2])
    return str((entry.get("env") or {}).get(toolset.ENV) or "")


def entry_for(app, old: "dict | None", command: str, args: "list[str]", chosen: str) -> dict:
    """The registration to write: this install, and whatever else the user keeps in the old one. A proxy of
    this shell replaces the one written there before; without one the old stays, it may be the user's own."""
    proxy, _held = shell_proxy()
    env = {k: str(v) for k, v in ((old or {}).get("env") or {}).items() if not (proxy and k.lower() in _PROXY)}
    named = chosen or (_set_of(old) if old else "core")
    env.update(UTF8_ENV, **proxy, **{toolset.ENV: named if named in toolset.SETS else toolset.DEFAULT})
    entry = {**(old or {}), "command": command, "args": args, "env": env}
    if app.key == "claude":
        entry["type"] = "stdio"
    if app.key == "codex":
        for limit, least in (("startup_timeout_sec", CODEX_START_S), ("tool_timeout_sec", CODEX_CALL_S)):
            had = entry.get(limit)
            entry[limit] = had if isinstance(had, (int, float)) and had >= least else least
        entry.pop("startup_timeout_ms", None)   # the older spelling of the same limit
        entry["env"] = entry.pop("env")   # tables go last
    return entry


def read_a_page(server: stdio_client.Session) -> str:
    """Ask a running server for a page that every working connection reaches; why it could not, or "". Fresh:
    a copy kept from an earlier run would hide that nothing gets out now."""
    try:
        page = server.call("omniseek_read", {"target": "https://example.com/", "staleness": "fresh"}, 60)
    except stdio_client.Problem as exc:
        return str(exc)
    return "" if page.get("matched") else str(page.get("reason") or "no reason given")


def prove(entry: dict) -> str:
    """Start the registration once, the way an app does. Returns a line about it; raises stdio_client.Problem."""
    with stdio_client.Session(entry["command"], entry["args"], entry["env"]) as server:
        line = f"started in {server.started_s:.1f} s, {len(server.tools())} tools"
        refused = read_a_page(server)
        return line + (f", but could not read https://example.com/ ({refused}): run `omniseek doctor`" if refused
                       else ", read a web page")


def _connect(app, command: str, args: "list[str]", chosen: str, dry: bool) -> "dict | None":
    """Register one app; returns the entry written, None when there was nothing to write."""
    old = app.entry()
    if old and old.get("url"):
        print(f"  {app.label}: uses the shared service at {old['url']}; left as it is.")
        return None
    entry = entry_for(app, old, command, args, chosen)
    if dry:
        print(f"  {app.label}: would write to {app.path()}:\n\n{app.block(entry)}\n")
        return entry
    print(f"  {app.label}: registered in {app.write(entry)}")
    before = [str(part) for part in [old.get("command"), *(old.get("args") or [])]] if old else []
    if before and before != [command, *args]:
        print(f"      it started this before: {' '.join(before)}")
    if entry["env"][toolset.ENV] == "full" and not chosen:
        print("      it lists every tool, as before; `omniseek setup --toolset core` lists the 7 everyday ones")
    for folder in app.folders():
        print(f"      the folder {folder} has a registration of its own, which wins there; to drop it, run there:\n"
              f"      claude mcp remove --scope local {NAME}")
    return entry


def main(argv: "list[str]") -> int:
    names, chosen, dry, i = [], "", False, 0
    known = {app.key: app for app in APPS}
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print(USAGE)
            return 0
        if arg == "--dry-run":
            dry = True
        elif arg.startswith("--toolset"):
            chosen = arg.partition("=")[2] if "=" in arg else "".join(argv[i + 1:i + 2])
            i += 0 if "=" in arg else 1
            if chosen not in toolset.SETS:
                print(f"--toolset takes one of: {', '.join(toolset.SETS)}", file=sys.stderr)
                return 2
        elif arg.lower() in (*known, "other", "all"):
            names.append(arg.lower())
        else:
            print(f"omniseek setup does not know {arg!r}\n\n{USAGE}", file=sys.stderr)
            return 2
        i += 1

    problem = unfit()
    if problem:
        print(problem, file=sys.stderr)
        return 1
    command, args = installed_command()
    print(f"This install: {' '.join([command, *args])}")
    if not names or "all" in names:
        apps = [app for app in APPS if app.found()]
    else:
        apps = [known[n] for n in dict.fromkeys(names) if n in known]
    done, bad = [], 0
    for app in apps:
        try:
            entry = _connect(app, command, args, chosen, dry)
        except Refused as exc:
            bad += 1
            print(f"  {app.label}: not registered, {exc}.\n      Put this there yourself:\n")
            print(app.block(entry_for(app, None, command, args, chosen)) + "\n")
            continue
        if entry:
            done.append((app, entry))
    if "other" in names or not apps:
        if not apps and "other" not in names:
            print("Found none of Claude Code, Codex and Cursor here.")
        print("For any other app that takes MCP servers, paste this where it keeps them:\n")
        print(APPS[2].block(entry_for(APPS[2], None, command, args, chosen)) + "\n")
    if shell_proxy()[1]:
        print("Your proxy address holds a login, so it was not written anywhere. If the app does not pass it on, "
              "add HTTPS_PROXY to the registration yourself.")
    if dry or bad and not done:
        return 1 if bad else 0

    print("Starting it the way the app does (a first start takes a while) ...", flush=True)
    proved = []
    for app, entry in done or [(APPS[2], entry_for(APPS[2], None, command, args, chosen))]:
        way = (entry["command"], entry["args"], entry["env"])
        if way in proved:   # two apps that start it alike need one proof
            continue
        proved.append(way)
        try:
            print(f"  {app.label + ': ' if len(done) > 1 else ''}{prove(entry)}", flush=True)
        except stdio_client.Problem as exc:
            print(f"  it did not work: {exc}\nRun `omniseek doctor`: it says what is wrong and what to do.")
            return 1
    if done:
        print("\n" + "\n".join(app.after for app, _entry in done))
        print("\nThen ask, for example:\n" + "\n".join(f"  {line}" for line in TRY))
    return 1 if bad else 0
