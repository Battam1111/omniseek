"""``omniseek key``: save an API key on this computer and ask its source whether it takes it.

A key is one small JSON file in the credentials folder. Written by hand it goes wrong without a word, most of all
on Windows: the folder is not there yet, Notepad puts .txt behind the name, PowerShell 5.1 saves UTF-16. Here the
folder, the name and the shape come from what each source declares (``auth.register_template``).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

USAGE = """\
usage: omniseek key [NAME]
       omniseek key --check [NAME] [--json]

Saves an API key on this computer, then asks its source once whether it works.

  no NAME   list the keys there are: what each is for, where to get it, and whether it is here
  NAME      ask for that key and save it. What you type is not shown; piped input works too,
            one line for each part of the key
  --check   only ask, with every key that is here or the one named; --json for one JSON document"""

# 400 is Stack Exchange's word for a key it does not know.
_REFUSED = re.compile(r"\b(?:400|401|403)\b|\bkey rejected\b|refuses the key|\blogin failed\b", re.IGNORECASE)
_ASK_INSTEAD = {"stackexchange": ["stackoverflow"]}   # a key that no source is named after or cannot do without


def _declared() -> "dict[str, tuple[list[str], str]]":
    """name -> (its parts, a line about it), for every key: a file whose declaration says where to get it
    (``_help``). Its parts are the plain text in it; a list beside them, such as Discord's channels, is optional
    and written by hand, as are the files that hold settings only."""
    from omniseek import server  # noqa: F401: loads every source, and each declares its own key
    from omniseek.core import auth

    return {name: (auth.text_parts(name), str(template["_help"]))
            for name, template in sorted(auth.TEMPLATES.items()) if template.get("_help")}


def _sources(key: str) -> "list[str]":
    """The sources to ask about this key."""
    from omniseek.core import fetcher

    return _ASK_INSTEAD.get(key) or [n for n in fetcher.all_adapter_names()
                                     if key in (n, getattr(fetcher.get_adapter(n), "key_file", None))]


def _check(keys: "list[str]") -> "list[dict]":
    """For each key: whether its sources take it (true, false, or null when one could not be asked just now), which
    those are, and what the first one that did not answer said."""
    import anyio

    from omniseek import source_health
    from omniseek.core import fetcher

    readers = {key: _sources(key) for key in keys}
    wanted = {name for names in readers.values() for name in names}
    entries = [{**entry, "explicit_only": False} for entry in fetcher.list_sources(verbose=True)
               if entry["name"] in wanted]

    async def ask() -> dict:
        rows = {row["name"]: row for row in await source_health._sweep(entries, 60.0)}
        for entry in entries:   # a source whose own check does not touch the key
            try_key = getattr(fetcher.get_adapter(entry["name"]), "atry_key", None)
            if try_key:
                works, said = await try_key()
                rows[entry["name"]] = source_health._row(entry, source_health._status(works, said, True), said)
        return rows

    rows = anyio.run(ask) if entries else {}
    found = []
    for key, names in readers.items():
        bad = [rows[name] for name in names if name in rows and rows[name]["status"] != "up"]
        refused = [row for row in bad if row["status"] == "blocked" or _REFUSED.search(row["detail"])]
        first = (refused or bad or [None])[0]
        found.append({"key": key, "sources": names,
                      "works": False if refused else (None if bad or not names else True),
                      "said": f"{first['name']}: {first['detail'] or first['status']}" if first else ""})
    return found


def _print_check(found: "list[dict]") -> None:
    for row in found:
        if row["works"]:
            print(f"{row['key']} works: {', '.join(row['sources'])} answer{'s' * (len(row['sources']) == 1)} with it.")
        elif row["works"] is None:
            print(f"{row['key']} could not be tried just now. {row['said']}")
        else:
            print(f"{row['key']} is refused. {row['said']}\n  To save another one: omniseek key {row['key']}")


def check_elsewhere(name: str = "") -> "list[dict]":
    """``--check`` in a process of its own, because several sources read their key once, when they load."""
    done = subprocess.run([sys.executable, "-m", "omniseek.cli", "key", "--check", "--json", *([name] if name else [])],
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
                          timeout=180, env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    return json.loads(done.stdout)


def _typed_here() -> bool:
    """Whether somebody can type an answer. On Windows isatty() says yes to the null device as well, which is what
    an AI app's shell gives a command, and the question would wait for ever."""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if os.name != "nt":
        return True
    import ctypes
    import msvcrt
    handle, mode = ctypes.c_void_p(msvcrt.get_osfhandle(sys.stdin.fileno())), ctypes.c_ulong()
    return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))


def _ask(parts: "list[str]") -> "list[str]":
    if not _typed_here():
        text = sys.stdin.read() if sys.stdin else ""
        return [line.strip("\ufeff \t\r\"'") for line in text.splitlines() if line.strip()]
    import getpass

    secret = ("key", "secret", "password", "token")
    return [(getpass.getpass if any(s in part for s in secret) else input)(f"{part}: ").strip(" \t\"'")
            for part in parts]


def _save(name: str, values: dict):
    from omniseek import where
    from omniseek.core import auth

    folder = where.credentials()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    held = auth.load(name)
    file, new = folder / f"{name}.json", folder / f"{name}.json.new"
    # Readable by this user alone from its first byte on, and in place only when it is whole.
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as out:
        json.dump({**(held if isinstance(held, dict) else {}), **values}, out, indent=2)
    os.replace(new, file)
    return file


def main(argv: "list[str]") -> int:
    if any(a in ("-h", "--help") for a in argv):
        print(USAGE)
        return 0
    asked = [a for a in argv if not a.startswith("-")]
    options = {a for a in argv if a.startswith("-")}
    if len(asked) > 1 or options - {"--check", "--json"} or options == {"--json"}:
        print(USAGE, file=sys.stderr)
        print("omniseek key takes one name; the key itself is asked for, so that it stays out of the shell's history",
              file=sys.stderr)
        return 2

    import logging
    logging.disable(logging.CRITICAL)
    from omniseek import where
    from omniseek.core import auth, fetcher
    declared = _declared()
    name = ""
    if asked:
        name = asked[0] if asked[0] in declared else getattr(fetcher.get_adapter(asked[0]), "key_file", None)
        if name not in declared:
            print(f"no key is called {asked[0]!r}. There are: {', '.join(declared)}", file=sys.stderr)
            return 2

    if "--check" in options:
        found = _check([name] if name else [key for key in declared if not auth.no_key(key)])
        print(json.dumps(found)) if "--json" in options else _print_check(found)
        return 1 if any(row["works"] is False for row in found) else 0

    if not name:
        for here, title in ((True, "Here:"), (False, "Not here:")):
            rows = [(key, line) for key, (_parts, line) in declared.items() if (not auth.no_key(key)) == here]
            print("\n".join([title, *(f"  {key:<21}{line}" for key, line in rows)]) if rows else "", end="\n" * bool(rows))
        print("\nTo add one: omniseek key NAME")
        return 0

    if where.has_table():
        print("The keys of this installation are kept by its own credential tool.", file=sys.stderr)
        return 2
    parts, line = declared[name]
    print(line, flush=True)
    try:
        given = _ask(parts)
    except (KeyboardInterrupt, EOFError):
        given = []
    if len(given) != len(parts) or not all(given):
        print(f"\nNothing saved: this key has {len(parts)} part{'s' * (len(parts) > 1)} ({', '.join(parts)}), and "
              f"{len([g for g in given if g])} came in. Run it in a terminal and paste the key there.", file=sys.stderr)
        return 1
    print(f"Saved in {_save(name, dict(zip(parts, given)))}", flush=True)
    found = check_elsewhere(name)
    _print_check(found)
    if found[0]["works"] is not False:
        print("Restart your AI app, so that it reads the key.")
    return 1 if found[0]["works"] is False else 0
