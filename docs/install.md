# Install options

<sub>[OmniSeek](../README.md)&nbsp;·&nbsp;**Install**&nbsp;·&nbsp;[Configuration](configuration.md)&nbsp;·&nbsp;[Tools](TOOLS.md)&nbsp;·&nbsp;[FAQ](faq.md)&nbsp;·&nbsp;[中文](install.zh.md)</sub>

OmniSeek runs on your own computer. Your AI app (Claude Code, Codex, Cursor and others) starts it when it
needs it and talks to it directly: no port, no token, no Docker. Everything below the first section is
optional.

**Contents:** [Quick install](#quick-install) · [Connect your app](#connect-your-app) ·
[Other ways to install](#other-ways-to-install) · [Optional extras](#optional-extras) ·
[Podcast and video transcription](#podcast-and-video-transcription) · [Proxies](#proxies) ·
[Advanced: HTTP service](#advanced-http-service) · [Advanced: Docker](#advanced-docker) ·
[Troubleshooting](#troubleshooting)

---

## Quick install

```bash
uv tool install omniseek
omniseek setup
```

The first command needs [uv](https://docs.astral.sh/uv/getting-started/installation/), which brings a
Python of its own if yours is older than 3.11. The second finds Claude Code, Codex and Cursor on this
computer, connects OmniSeek to each, and starts it once to prove that it works. Restart the app, and ask
it something.

**No uv yet?** On macOS and Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`. On Windows:
`powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`. Or `brew install uv`.

**The terminal does not know `omniseek`?** uv puts it in `~/.local/bin` (Windows:
`%USERPROFILE%\.local\bin`), and warns when that folder is not on your `PATH`. Run
`uv tool update-shell`, open a new terminal, and go on from the second command.

**Anything else wrong?** `omniseek doctor` tries every part: the install, the data folder, the proxy, the
extras, and each app's connection, with a page read and a search. What fails comes with what to do about it.
`omniseek doctor --sources` asks every source, one by one, whether it answers from your network; that takes
about half a minute.

## Connect your app

`omniseek setup` does Claude Code, Codex (its CLI, its app and its IDE extension) and Cursor. Name one to do
only that one, as in `omniseek setup cursor`; add `--dry-run` to see what it would write. The rest of the
app's settings stay as they are.

**Any other app** (Claude's desktop app, VS Code, Windsurf, Cline and so on): `omniseek setup other` prints
the block to paste where the app keeps its MCP servers. In Claude's desktop app that is Settings > Developer
> Edit Config; for Copilot in VS Code and in the terminal it is `~/.copilot/mcp-config.json`. A file that
calls its outer key `servers`, such as `.vscode/mcp.json`, takes the inner part of the block.

**How many tools.** A new connection gets the seven everyday tools, so that the other eleven do not take room
in every conversation. `omniseek setup --toolset research` adds paper maps, people and institutions;
`--toolset full` gives all eighteen. Without `--toolset`, a connection that is already there keeps what it
has. The table of all tools is in the [README](../README.md#tools).

**By hand.** `setup` writes nothing you could not write yourself. Use the full path of the command (`which
omniseek`; on Windows `where.exe omniseek`), because an app opened from the Dock or the Start menu may not
know your terminal's `PATH`:

```bash
claude mcp add --scope user omniseek -- /full/path/to/omniseek
codex mcp add omniseek -- /full/path/to/omniseek
```

Cursor reads the block that `omniseek setup other` prints from `~/.cursor/mcp.json` (every project) or
`.cursor/mcp.json` (one project).

## Other ways to install

**pipx** (needs Python 3.11 or newer; the one that comes with macOS is older, so name another):

```bash
pipx install --python python3.12 omniseek
omniseek setup
```

**pip in a virtual environment.** The command then exists only inside that environment, so run it by its
path. `setup` gives your app the full path, and nothing has to be activated:

```bash
python3.12 -m venv ~/.omniseek-venv
~/.omniseek-venv/bin/pip install omniseek
~/.omniseek-venv/bin/omniseek setup
```

(On Windows: `~\.omniseek-venv\Scripts\pip.exe` and `~\.omniseek-venv\Scripts\omniseek.exe`.)

**From a clone** (to work on it): `git clone https://github.com/Battam1111/omniseek && cd omniseek`, then
`uv tool install --editable .` and `omniseek setup`.

## Optional extras

The plain install covers 200+ sources. Extras add abilities that need large or differently licensed
libraries. Name them in brackets:

```bash
uv tool install "omniseek[pdf]"
uv tool install --python 3.12 "omniseek[pdf,ocr]"
```

| Extra | What it adds | Good to know |
|---|---|---|
| `pdf` | Reading PDF files and papers in full | Uses PyMuPDF (AGPL-3.0); installing it means you accept its license |
| `asr` | Transcribing podcasts and videos | Also needs PyTorch, see the next section |
| `ocr` | Reading text inside images and scanned pages | Brings onnxruntime |
| `recall` | Finding by meaning, across languages, what your agent has already seen | Brings PyTorch; needs a model you download, see [Configuration](configuration.md#advanced) |
| `walled` | Sites behind your own login, through your own Chrome | Off until you turn it on, see [Sites behind a login](walled-sources.md) |

- **Name every extra you want, every time.** A second `uv tool install` replaces the first one, extras
  included. `uv tool upgrade omniseek` keeps them.
- **`asr`, `ocr` and `recall` want `--python 3.12`**, as in the second line above. uv otherwise picks the newest
  Python, and their compiled libraries take a while to arrive there.
- Restart your app afterwards. `omniseek doctor` lists the extras you have, and the command for each one you
  do not.

**API keys** are optional too: almost everything that is on by default works without one. A few free keys are
worth adding. With one from OpenAlex you get ten times as many paper searches a day, with one from Semantic
Scholar it stops refusing at busy hours, and Bluesky and CORE are not asked until you add theirs.
`omniseek key` lists them all and says where to get each; `omniseek key openalex` saves one and tries it. More in
[Sources that need an API key](configuration.md#sources-that-need-an-api-key).

## Podcast and video transcription

Transcription runs on your own computer, with FunASR on top of PyTorch. The `asr` extra leaves PyTorch to
you, because the right one differs by machine: on Linux the usual one brings NVIDIA's CUDA libraries, well
over 1.5 GB of downloads where the CPU one is about 200 MB. Pick your line:

| Machine | Command |
|---|---|
| macOS, Windows | `uv tool install --python 3.12 "omniseek[asr]" --with torch --with torchaudio` |
| Linux, no NVIDIA GPU | `uv tool install --python 3.12 "omniseek[asr]" --with torch --with torchaudio --torch-backend cpu` |
| Linux with an NVIDIA GPU | `uv tool install --python 3.12 "omniseek[asr]" --with torch --with torchaudio --torch-backend auto` |

With pip in a virtual environment, install PyTorch first and then the extra. On Linux without a GPU:
`pip install torch torchaudio --index-url https://download.pytorch.org/whl/cpu`, then
`pip install "omniseek[asr]"`. On macOS and Windows plain `pip install torch torchaudio` is fine.

**Disk and time.** On an Apple silicon Mac the installed tool grows from about 170 MB to 1.2 GB, and the
first transcription downloads a speech model of 0.9 GB, so plan for about 2.5 GB. In our test that first call
took a minute and a quarter for a 45-second slice, download included. Every transcript is kept, so asking
again about the same one takes no time.

## Proxies

If you need a proxy to reach the web, OmniSeek uses the one you already have. It follows `HTTPS_PROXY`,
`HTTP_PROXY`, `ALL_PROXY` and `NO_PROXY` when your app passes them on, and otherwise the proxy in the system
settings of Windows or macOS. `omniseek doctor` says which one is in use.

An app opened from the Start menu or the Dock does not see what you set in a terminal. So when the terminal
has a proxy, `omniseek setup` writes it into the connection (not one that holds a user name and password). A
proxy chosen by a script (a PAC file) is not read: set the variables instead.

## Advanced: HTTP service

One OmniSeek can serve several apps, or other machines:

```bash
omniseek serve
```

It listens on `127.0.0.1:8765` and runs until you press Ctrl+C. The first start makes a token, in
`~/.omniseek/credentials/omniseek_http.json`; without that token nothing gets in. It prints the line that
connects Claude Code:

```bash
claude mcp add --scope user --transport http omniseek http://127.0.0.1:8765/mcp --header "Authorization: Bearer <token>"
```

`--port 9000` picks another port. While it runs, it also reruns your saved searches on their schedule, reads
the feeds it follows into the local index every six hours, and asks each source four times a day whether it
still answers.

To let other machines in, set `OMNISEEK_HTTP_HOST` to the address it should listen on. Then put it behind a
firewall or a reverse proxy and keep the token to yourself: whoever has it can use your logins through
OmniSeek.

## Advanced: Docker

A prebuilt image is published for amd64 and arm64 as `ghcr.io/battam1111/omniseek` (about 390 MB unpacked). It
runs the HTTP service on port 8765. There is no browser in it, so sites behind a login need the plain install.

```bash
docker run -d --name omniseek -p 127.0.0.1:8765:8765 -v "$HOME/.omniseek-docker:/root/.omniseek" ghcr.io/battam1111/omniseek
```

On first start it creates a token, prints it in `docker logs omniseek`, and saves it to
`~/.omniseek-docker/credentials/omniseek_http.json` on your machine. Settings, cache and what your agent has
found live in that folder too, so they survive `docker rm`; files you want OmniSeek to read go in
`~/.omniseek-docker/inbox`. Connect with the `claude mcp add` line above. Check that it is up with
`curl http://127.0.0.1:8765/healthz`.

**docker compose.** The repo's `docker-compose.yml` runs the same prebuilt image and keeps its state in
`./.omniseek` next to the file (token: `./.omniseek/credentials/omniseek_http.json`):

```bash
git clone https://github.com/Battam1111/omniseek && cd omniseek
docker compose up -d
```

To build the image yourself instead (for example with extras baked in), use the `build` profile:

```bash
EXTRAS="[pdf]" docker compose --profile build up -d --build omniseek-build
```

Only run one of the two services at a time; both use port 8765.

**Docker over stdio.** `Dockerfile.stdio` builds a variant that speaks stdio instead of HTTP, for
clients that start the container themselves.

## Troubleshooting

Start with `omniseek doctor`. It tries every part and says what to do about each one that fails.

| What you see | Cause and fix |
|---|---|
| `ERROR: Could not find a version that satisfies the requirement omniseek` | Your `pip` belongs to Python 3.10 or older. Use `uv tool install omniseek`, or a Python 3.11+ virtual environment. |
| The app says it cannot start OmniSeek, or `claude mcp list` shows `✘ Failed to connect` | Run `omniseek setup` again: it writes the full path of the command and tries it. Then restart the app. |
| The tools do not show up in the app | Apps read their connections when they start. Quit the app completely and open it again. |
| `this feature needs the optional 'asr' dependencies` | Install the `asr` extra and PyTorch as in [Podcast and video transcription](#podcast-and-video-transcription). |
| You installed `ocr` or `recall` and `omniseek doctor` still says it is missing, or installing `asr` tries to compile something and stops | Your Python is newer than the libraries they need. Add `--python 3.12`, as in [Optional extras](#optional-extras); the doctor prints the whole command. |
| Windows: `uv tool upgrade` ends with `Failed to install entrypoint` and `being used by another process` | An app was running OmniSeek during the upgrade. The new version is in place (`uv tool list` shows it); restart the app to use it. |
| `refusing to start: cannot stat token file` | The HTTP service was started without its token. `omniseek serve` makes one. |
| A search says that a source did not answer | The answer names the source and the reason: a missing key, a login page, a rate limit. `omniseek doctor --sources` asks them all, one by one. |

More answers in the [FAQ](faq.md).
