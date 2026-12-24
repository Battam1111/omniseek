"""The ``omniseek`` command: bare, the MCP server over stdio (what an AI app starts); ``setup`` connects the
apps on this computer; ``doctor`` says what works and what to do about the rest; ``key`` saves an API key;
``serve`` runs the one HTTP server that several apps share.

The console script enters here, so this module imports only the standard library, and only parts of it that
need no compiled module. The server's own imports bring in the whole engine; on a Python that has lost
part of its standard library (uv once left such a 3.12 on Windows and reported success) they end in a bare
``No module named '_socket'``, and nothing there tells a person what to do. Here the missing part is named,
and ``doctor`` still runs.
"""
from __future__ import annotations

import os
import sys

USAGE = """\
usage: omniseek [--toolset core|research|full]     the MCP server over stdio (your AI app starts this)
       omniseek setup [app ...] [--toolset NAME]   connect Claude Code, Codex and Cursor
       omniseek doctor [--sources] [--json]        check this install and say what to fix
       omniseek key [NAME]                         list the API keys there are, or save one
       omniseek serve [--port N]                   one HTTP server that several apps share
       omniseek --version

`omniseek setup --help` and `omniseek doctor --help` list every option."""

SERVE_USAGE = """\
usage: omniseek serve [--port N]

Runs one server over HTTP that several apps can share, until Ctrl+C. It listens on this computer only and
wants a token with every request; the first start makes that token and says where it is.

  --port N   where to listen (default: OMNISEEK_HTTP_PORT, else 8765)

OMNISEEK_HTTP_HOST=0.0.0.0 lets other computers in. Put a firewall or a reverse proxy in front of it first:
whoever has the token uses this computer's keys and logins."""


def _take_toolset(args: "list[str]") -> "tuple[list[str], str]":
    """``args`` without --toolset, and an error message or "". The choice goes into the environment, where
    the server reads it; the command line wins over a value already there."""
    from omniseek import toolset

    rest, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg == "--toolset" or arg.startswith("--toolset="):
            value = arg.partition("=")[2] if "=" in arg else (args[i + 1] if i + 1 < len(args) else "")
            if value not in toolset.SETS:
                return args, f"--toolset takes one of: {', '.join(toolset.SETS)}"
            os.environ[toolset.ENV] = value
            i += 1 if "=" in arg else 2
            continue
        rest.append(arg)
        i += 1
    return rest, ""


def _serve() -> int:
    """The MCP server over stdio."""
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            print("OmniSeek is an MCP server: your AI app starts it and talks to it here, so there is nothing "
                  "to type.\nTo connect an app: omniseek setup    To check this install: omniseek doctor    "
                  "To stop: Ctrl+C", file=sys.stderr)
    except ValueError:  # stdin already closed
        pass
    try:
        from omniseek import server
    except ImportError as exc:
        from omniseek import doctor
        lost = doctor.missing_stdlib()
        if not lost:
            raise
        print(f"OmniSeek cannot start: {exc}.\n{doctor.broken_python(lost)}", file=sys.stderr)
        return 1
    server.main()
    return 0


def _serve_http(args: "list[str]") -> int:
    """The HTTP server, after what a first start lacks is put in place: a port and a token."""
    if any(a in ("-h", "--help") for a in args):
        print(SERVE_USAGE)
        return 0
    port = os.environ.get("OMNISEEK_HTTP_PORT", "").strip() or "8765"
    if args and args[0].partition("=")[0] == "--port":
        port = args[0].partition("=")[2] if "=" in args[0] else "".join(args[1:2])
        args = args[1 if "=" in args[0] else 2:]
    if args or not port.isdigit():
        print(SERVE_USAGE, file=sys.stderr)
        print(f"omniseek serve does not know {args[0]!r}" if args else f"--port takes a number, not {port!r}",
              file=sys.stderr)
        return 2
    import json
    import secrets

    from omniseek import where

    token_file = where.credentials() / "omniseek_http.json"
    if not token_file.exists():
        token_file.parent.mkdir(parents=True, exist_ok=True)
        # Readable by this user alone from its first byte on.
        with os.fdopen(os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            json.dump({"token": secrets.token_urlsafe(32)}, out)
        print(f"Made a token: {token_file}")
    print(f"To connect Claude Code, with the token from {token_file}:\n"
          f"  claude mcp add --scope user --transport http omniseek http://127.0.0.1:{port}/mcp "
          '--header "Authorization: Bearer TOKEN"', flush=True)
    os.environ["OMNISEEK_HTTP_PORT"] = port
    from omniseek import serve_http
    serve_http.main()
    return 0


def main(argv: "list[str] | None" = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if hasattr(sys.stdout, "reconfigure"):
        # An agent's shell reads this through a pipe, where Windows encodes in its own code page: a path with
        # characters that page lacks is printed escaped instead of ending the command.
        sys.stdout.reconfigure(errors="backslashreplace")
    if args and args[0] == "setup":
        from omniseek import clients
        return clients.main(args[1:])
    if args and args[0] == "doctor":
        from omniseek import doctor
        return doctor.main(args[1:])
    if args and args[0] == "key":
        from omniseek import keys
        return keys.main(args[1:])
    if args and args[0] == "serve":
        return _serve_http(args[1:])
    if args and args[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    if args and args[0] in ("-V", "--version", "version"):
        from omniseek import __version__
        print(f"omniseek {__version__}")
        return 0
    args, problem = _take_toolset(args)
    if args or problem:
        print(USAGE, file=sys.stderr)   # first: whoever shows only the last line shows the complaint
        print(problem or f"omniseek: unknown argument {args[0]!r}", file=sys.stderr)
        return 2
    return _serve()


if __name__ == "__main__":
    sys.exit(main())
