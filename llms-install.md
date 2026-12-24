# Installing OmniSeek (a guide written for AI agents)

OmniSeek is a self-hosted MCP server that lets AI agents search podcasts and videos, Chinese
communities, citation graphs, and sites behind your own login (off by default). It runs over stdio:
the app starts the `omniseek` command itself. No port, no token, no Docker.

## Install and connect

```bash
uv tool install omniseek
omniseek setup
```

`omniseek setup` finds Claude Code, Codex and Cursor on this computer, registers OmniSeek in each under
the full path of the command, starts it once and reads a page through it. Exit code 0 means every
connection works. Anything else comes with a line that says what to do.

- **One app only:** `omniseek setup claude`, `omniseek setup codex` or `omniseek setup cursor`. The
  app's other settings are left alone; `--dry-run` shows what would be written.
- **Any other app that takes MCP servers:** `omniseek setup other` prints the JSON block to paste.
- **`uv` is missing:** `curl -LsSf https://astral.sh/uv/install.sh | sh` on macOS and Linux,
  `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"` on Windows. uv
  brings a Python of its own when the computer's is older than 3.11.
- **The shell does not find `omniseek` right after the install:** run it by its path,
  `~/.local/bin/omniseek setup` (Windows: `%USERPROFILE%\.local\bin\omniseek.exe setup`). That is
  enough, because `setup` registers the full path.

Do not run `uvx omniseek setup`: that copy lives in a cache uv may clear, and `setup` refuses it. Do not
register the bare name `omniseek` by hand either: an app opened from the Dock or the Start menu may not
have it on its `PATH`.

## Verify

```bash
omniseek doctor
```

It tries every part of the install and every app's connection, reads a page and runs a search, and says
what to do about each thing that fails (`--json` for one JSON document). Exit code 0 means everything
works. Then ask the human to restart the app: a running app does not pick up a new connection.

## How many tools

A new connection gets the seven everyday tools. `omniseek setup --toolset research` adds paper maps,
people and institutions; `--toolset full` gives all eighteen.

## Optional extras

Each brings libraries under their own licenses (see `NOTICE`): `pdf` (PDF reading, PyMuPDF under
AGPL-3.0), `ocr` (text in images), `asr` (podcast and video transcription), `recall` (finding by meaning
what was seen before), `walled` (sites behind a login).

```bash
uv tool install "omniseek[pdf]"
uv tool install --python 3.12 "omniseek[pdf,ocr]"
```

Name every extra you want each time, because a second `uv tool install` replaces the first. `ocr`, `asr`
and `recall` want `--python 3.12`. Transcription also needs PyTorch; the exact command for this computer is
in what `omniseek doctor` prints, and the disk cost is in `docs/install.md`.

## Advanced: HTTP or Docker

Only when several apps or computers share one OmniSeek. `omniseek serve` runs it over HTTP on
`127.0.0.1:8765`, makes its bearer token on the first start and prints how to connect. The Docker image is
`ghcr.io/battam1111/omniseek`. Both are in `docs/install.md`.

## Notes for the agent

- Sites behind a login ship OFF. They turn on only when the human configures their own account in
  `~/.omniseek/profile.json` (see `docs/walled-sources.md`). Do not turn them on for the human.
- Almost everything that is on by default works without an API key. Do not ask for keys up front. A
  search says which sources it did not ask for want of one. `omniseek key` lists the keys and where to get
  each; the human saves one by running `omniseek key NAME` in a terminal, so that it never passes through you.
- Optional: set `OMNISEEK_CONTACT_EMAIL` so Crossref, SEC, and Unpaywall serve requests in their
  faster lane.
