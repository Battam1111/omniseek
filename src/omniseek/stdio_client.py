"""A small MCP client over stdio: start a server exactly as an app's config registers it, and talk to it.

``setup`` proves a registration by running it, and ``doctor`` checks the ones it finds. Reading a config back
only shows that something was written; a wrong path, a broken Python, a missing proxy or a console that mangles
Chinese text all show up in a real conversation and nowhere else.

Standard library only: a check has to run when the install it checks does not.
"""
from __future__ import annotations

import collections
import json
import os
import subprocess
import threading
import time

PROTOCOL = "2025-06-18"
START_S = 180.0   # a first start compiles every module; the apps' own limits are compared by the caller

# What an app passes on of its own environment. Codex passes a fixed list (codex-rs/rmcp-client/src/utils.rs,
# read 2026-12-24) and Claude Code passes everything; the check uses the shorter one, so a registration
# that works here works in both.
PASSED_ON = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TERM", "TMPDIR", "TZ",
             "__CF_USER_TEXT_ENCODING", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE",
             "PATHEXT", "COMSPEC", "SYSTEMROOT", "SYSTEMDRIVE", "USERNAME", "USERDOMAIN", "USERPROFILE",
             "HOMEDRIVE", "HOMEPATH", "PROGRAMFILES", "PROGRAMFILES", "PROGRAMDATA", "LOCALAPPDATA", "APPDATA",
             "TEMP", "TMP")


class Problem(Exception):
    """The server did not start, stopped, answered with an error, or did not answer in time."""


class Session:
    """One running server, stopped when the ``with`` block ends. ``started_s``: seconds from the launch to the
    answer to ``initialize``; ``tail``: the last lines the server printed on stderr."""

    def __init__(self, command: str, args: "list[str]", env: "dict[str, str]") -> None:
        self.tail: "collections.deque[str]" = collections.deque(maxlen=60)
        self._replies: "dict[int, dict]" = {}
        self._news = threading.Condition()
        self._last = 0
        keep = {name: value for name, value in os.environ.items() if name.upper() in PASSED_ON}
        began = time.monotonic()
        try:
            self._proc = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, env={**keep, **env})
        except OSError as exc:
            raise Problem(f"cannot run {command}: {exc.strerror or exc}") from None
        for target in (self._read_replies, self._read_log):
            threading.Thread(target=target, daemon=True).start()
        try:
            self.server = self.request("initialize", {
                "protocolVersion": PROTOCOL, "capabilities": {},
                "clientInfo": {"name": "omniseek-check", "version": "1"}}, START_S)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.close()
            raise
        self.started_s = time.monotonic() - began

    def __enter__(self) -> "Session":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _read_replies(self) -> None:
        for raw in self._proc.stdout:
            try:
                message = json.loads(raw)
            except ValueError:
                continue   # not a protocol line; what the server prints belongs on stderr
            if isinstance(message, dict) and "id" in message and "method" not in message:
                with self._news:
                    self._replies[message["id"]] = message
                    self._news.notify_all()
        with self._news:   # end of output: whoever waits looks again
            self._news.notify_all()

    def _read_log(self) -> None:
        for raw in self._proc.stderr:   # always read: a full pipe would stop the server
            self.tail.append(raw.decode("utf-8", "replace").rstrip())

    def _send(self, message: dict) -> None:
        try:
            self._proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            self._proc.stdin.flush()
        except (OSError, ValueError):
            raise Problem(self._ended()) from None

    def _ended(self) -> str:
        try:
            code = self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            return "the server closed its input"
        said = next((line for line in reversed(self.tail) if line.strip()), "")
        return f"the server stopped (exit code {code})" + (f": {said.strip()[:300]}" if said else "")

    def request(self, method: str, params: dict, budget_s: float) -> dict:
        """The ``result`` of one request, waited at most ``budget_s`` seconds."""
        self._last += 1
        number = self._last
        self._send({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        until = time.monotonic() + budget_s
        with self._news:
            while number not in self._replies:
                left = until - time.monotonic()
                if left <= 0:
                    raise Problem(f"no answer to {method} within {budget_s:.0f} s")
                self._news.wait(min(left, 1.0))
                if number not in self._replies and self._proc.poll() is not None:
                    raise Problem(self._ended())
            reply = self._replies.pop(number)
        if "error" in reply:
            raise Problem(f"{method}: {(reply['error'] or {}).get('message', reply['error'])}")
        return reply.get("result") or {}

    def tools(self) -> "list[str]":
        return [tool["name"] for tool in self.request("tools/list", {}, 60).get("tools", [])]

    def call(self, tool: str, arguments: dict, budget_s: float) -> dict:
        """One tool call's JSON answer."""
        result = self.request("tools/call", {"name": tool, "arguments": arguments}, budget_s)
        text = "".join(part.get("text", "") for part in result.get("content", []) if part.get("type") == "text")
        if result.get("isError"):
            raise Problem(f"{tool}: {text[:300]}")
        try:
            return json.loads(text)
        except ValueError:
            raise Problem(f"{tool} answered with something that is not JSON: {text[:200]}") from None

    def close(self) -> None:
        """End the server the way an app does (its input closes), then by force."""
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
