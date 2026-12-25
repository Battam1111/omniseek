# Changelog

All notable changes to OmniSeek are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning is SemVer.

Entries below the rename note predate it and use the project's former name, penumbra; they are
history and are kept as written.

## [0.4.0] - 2026-12-25

One command connects your AI app, and one says what is wrong. This release was tried from nothing on
Windows, macOS and Linux, and what went wrong there is what changed here.

### Added

- **`omniseek setup`** finds Claude Code, Codex and Cursor on the computer, connects OmniSeek to each,
  and starts it once to prove that it works. For any other app, `omniseek setup other` prints the block
  to paste. `--dry-run` shows what it would write.
- **`omniseek doctor`** tries every part (the install, the keys, the proxy, the extras, each app's
  connection, a page read and a search), and says for everything that fails which command or which page
  puts it right. `omniseek doctor --sources` asks every source, one by one, whether it answers from
  where you are.
- **`omniseek key`** lists the keys there are: what each is for, where to get it, whether you have it.
  `omniseek key openalex` saves one and tries it at once; `omniseek key --check` tries them all.
- **`omniseek serve`** runs the HTTP service. It makes its own token at the first start and prints the
  line that connects an app.
- **Fewer tools to begin with.** A new connection lists the seven everyday tools, so the other eleven
  do not take room in every conversation; `--toolset research` or `--toolset full` lists more.
  Connections that are already there keep all eighteen.
- **Proxies.** OmniSeek uses the proxy your app or your system already has, and `omniseek doctor` says
  which one that is.

### Changed

- **An empty answer means that the sources looked and found nothing.** A missing key, a refused key, a
  page that asks for a login, a robot check, a used-up free budget (and when it comes back) and a site
  that is down are told apart, and each source that could not answer is named with its reason.
- **The first ten results are more often about what you asked.** How new and how popular a page is now
  raises its relevance, where it used to be added to it: a fresh post about something else no longer stands
  above an older one that answers. A question in Chinese is matched as a whole, so a page needs its parts
  close together. Finding by meaning brings only what is clearly alike. On 60 recorded questions, every
  result graded, 79% of the first ten were on the topic, up from 68%; for questions in Chinese, 76%, up
  from 60%.
- **Collecting an answer sends nothing.** You can ask with a short wait and ask again a little later for
  the rest (`staleness="cache_only"`). For some sources the second call used to send requests of its
  own. Now it only reads what the first one brought in, and `_meta.not_kept` names the sources that have
  nothing to read yet.
- **No browser is touched until you allow it.** Sites behind a login are off by default as before, and
  that now holds for every way in: a source named alone, named among others, or reached through the
  address of a page. OmniSeek opens tabs of its own and closes those; yours stay as they are.
- **YouTube, WeChat articles, Discord and the job pages of ByteDance and Feishu** were filed with the
  sites behind a login, and refused when you named them. They need none, and answer.
- **No browser in the package or the image.** There is no Chromium to install any more, and the image is
  about 150 MB to download instead of about 600 MB. The few sources that need a browser use your own
  Chrome, when you allow it.
- **Without an OpenAlex key**, the AI labs' papers stay out of the broad search, so that the free daily
  budget lasts for the paper searches you ask for.
- **The weekly page of source health** says in plain words what answered, what refused GitHub's
  machines, and what was not asked.
- The figure under "See the difference" (README in each language, and the site home page) is
  redrawn on the video's own timeline: the 87 minutes as one line whose height is how densely he
  speaks, web search's two answers as a shaded stretch at minutes 1 to 8, and OmniSeek's find as
  the amber point at 1:21:51. The question, the full quote and the link to that second now sit
  under the figure as text. 0.6 to 0.7 MB per GIF instead of 3.7 MB; rendered by
  `assets/masters/gen_seek_demo.py` from `assets/masters/seek-demo.html`. The side-by-side
  comparison GIFs stay in the repo for reference.
- The infographic of the three recorded questions (`docs/compare.md`, `docs/compare.zh.md`, the site
  home page) is redrawn in the same style, each question in its own shape: the minute on the video's
  timeline, the comments as bars of their likes (all three that OmniSeek returned: 3,994, 1,954 and
  1,271), the papers that cite both as one dot each where the two seed papers overlap. The 38-second
  side-by-side video gives way to a 23-second one told on the same timeline
  (`assets/demo/seek-{en,zh}-dark.mp4`, `seek-en-light.mp4`).

### Fixed

- **What it finds is kept.** The local index was only written by the HTTP service, so an OmniSeek that your
  app starts itself, which is the usual way, kept nothing for later searches. Now it does, several apps at
  the same time too, and answers say which of the finds were `seen_before`.
- **Finding by meaning on any computer** (the `recall` extra). It only knew Apple's GPU; anywhere else it held
  all the cores for a long time and the words' own hits were lost with it. It uses an Nvidia GPU where there
  is one and otherwise a quarter of the processor, behind everything else, and the hits by words always come.
- **The cache no longer grows for ever.** Answers whose time was up stayed on the disk unless the HTTP
  service ran; every start now clears them away.
- **LinkedIn, X, Quora, Glassdoor, Zhihu and six more sites** are found through a web search engine, and the
  one that asked for no key, DuckDuckGo, now meets every program with a puzzle for humans. OmniSeek does not
  try to get past it. These sites came back empty as if there were nothing; now they are not asked without a
  Brave Search key, the answer says so, and `omniseek key brave` saves one (the first $5 of each month are
  free, about 1,000 searches).
- **Reddit.** Its archive took in nothing after December 17 and has been down since December 21, and the one
  who runs it cannot say when it will be back. The answer says so. With a Brave Search key, a search that
  names Reddit gives the titles and excerpts the search engine has until the posts can be read again.
- **Windows.** It installs and runs from folders with any name (spaces, Chinese characters, `&`); every
  language prints in PowerShell; key files and settings saved by PowerShell or Notepad are read in the
  encoding they were saved in; the database of AI incidents can be built.
- **The newest Python.** `uv tool install` picks it, and some extras have no build for it yet: asking for
  one then made uv remove OmniSeek altogether. Now the rest installs, and `omniseek doctor` prints the
  command that gets the extra.
- **A page that sends you to its login page** is reported as such. The login page used to come back as if
  it were the content.
- **A search that ran out of time** no longer leaves an empty answer behind for the next one to read, and
  an empty answer that is kept for a few minutes keeps its reason.
- **Your own GitHub stars** are listed from the account of the key, whoever's key it is.

### Removed

- `scripts/bootstrap.sh`, `launch_cdp.sh`, `creds_doctor.py`, `health_sweep.py` and `prewarm.py`:
  `omniseek setup`, `doctor`, `key` and `serve` do their work.
- Two old work reports, `REPORT.md` and `FINDINGS.md`.

## [0.3.0] - 2026-11-11

A front-page and install-path release: a stranger should get from the README to a working
connection with two commands, and every place that explains installing should say the same thing.

### Changed

- **New tagline.** "Give your AI agent the parts of the internet web search doesn't reach."
  (Chinese 「给你的 AI Agent 接上网页搜索够不到的那部分互联网。」). The old one is listed as retired
  in `docs/BRAND.md`.
- **One install path.** `uv tool install omniseek` then `claude mcp add omniseek -- omniseek`,
  Python 3.11+. A plain `pip install` into a virtual environment puts `omniseek` where Claude Code
  cannot find it (the client reports the executable is not in `PATH`), so pip is now an alternative
  that registers the absolute path. README, site, PyPI page and `llms-install.md` say the same thing.
- **HTTP and Docker moved to `docs/install.md` as advanced setups**, with a one-line `docker run`.
  `docker-compose.yml` now pulls `ghcr.io/battam1111/omniseek` by default; building from source sits
  in its own `build` profile.
- **README is a signpost.** The first screen is the tagline, a short description, one example
  question, the two commands and a link to the docs; details live in `docs/`. Image links are
  absolute so they render on PyPI and Glama. Internal project words were replaced with plain ones.
- **New PyPI summary** in `pyproject.toml`, mirrored in `server.json`.
- **`server.json` lists the PyPI package as stdio** (`uvx omniseek`, no port, no token), the way
  the README installs it. The Docker image is the second entry: HTTP on `127.0.0.1:8765` with its
  bearer token.
- **Shorter server instructions.** Each connection gives the agent about 1,000 characters in plain
  words (0.2.1 gave 12,670); every tool and returned field is described in `docs/TOOLS.md`.
- **The FAQ says it plainly**, and says what OmniSeek does rather than what other tools cannot do.
- **One tag releases everything.** Pushing `v<version>` runs one workflow, `release.yml`: install
  and boot check, build, upload to PyPI (by Trusted Publishing, so no PyPI token is stored; a
  version already on PyPI is left as it is), the GitHub Release with this changelog's section for
  that version as its notes, the amd64 and arm64 image to GHCR, then `server.json` to the MCP
  Registry. Each step runs only after the one before it passed. `publish-image.yml` is folded into
  it.
- **Site:** new tagline and quick start, install commands no longer cut off on phones, and six
  pages by capability (cross-lingual search, podcast transcription, Zhihu, research monitoring,
  citation graph, Bilibili), each with an example that was actually run. The capability cards on
  the home page sit in rows of three.
- **Hero images and social card re-rendered with the new tagline** (English, Chinese, Japanese;
  light and dark). The site's link-share image is the social card again.
- **README header:** one logo image (`assets/logo-lockup.png`, mark and wordmark) that reads on
  GitHub's light and dark pages alike, with the tagline under it as text in each language. GitHub
  picks a light or dark image by the system setting, not by the page theme, so a pair could show the
  wrong one. The bold tagline line that repeated the hero image is gone.
- **Brand colours only.** The hero, social card, demo figure and site stylesheet now use only the
  colours in `docs/BRAND.md`; softer text and lines are navy or white at lower opacity instead of
  separate greys. The light demo figure ends in a white panel framed in blue instead of a navy
  block, and its corners are transparent so it sits cleanly on GitHub's light and dark pages.
- **The site follows the reader's light or dark setting.** It had only a dark look; it now has a
  light one too, picked by the system theme, and the demo figure switches with it. On phones the
  figure is a narrower version stacked to fit the screen, so its text stays readable.
- **Latin text no longer falls back to a Chinese font** on the site and in the terminal GIFs, where
  hyphens were drawn as long dashes.
- **Chinese and Japanese READMEs:** the quoted "four-year" phrase in the third layer now renders in
  italics instead of showing its asterisks, and the demo figure's alt text uses the same layer
  names as the figure.
- **Docs say it plainly.** The configuration, tools, patterns and login-site pages, the source
  catalog header and the Japanese README use everyday words instead of project jargon: "sites
  behind a login", "access level", "run only when named", "source review". Field values and names
  in code (`access_tier`, the `walled` extra, `omniseek_curator_*`) are unchanged. The catalog tag
  for sources that never join a broad search is now `by-name-only`. The Japanese README follows
  the current English and Chinese structure (two-command install, plain-language tables).

### Added

- `sniffio` is a declared dependency (it was imported but only arrived transitively).
- `docs/install.md` (and a Chinese version) covers clients other than Claude Code, including a
  Cursor config block, and how to install torch per platform before using `[asr]`.
- CI job that installs the package and runs a real MCP handshake (initialize and tools/list) over
  stdio, then over HTTP on `127.0.0.1` and on `localhost`. A health-check URL alone no longer counts
  as a passing server.
- Image URLs in the READMEs and on the site end with `?v=<date>`, so GitHub shows a re-rendered
  picture at once instead of the cached old one; `scripts/brand_lint.py` fails on an unversioned one.
- `scripts/brand_lint.py` also fails on Markdown emphasis that GitHub would show as literal
  asterisks (a `*` wedged between a letter and a quote mark, common in Chinese and Japanese text).
- **A side-by-side comparison from one real run** in the READMEs ("See the difference") and on the
  site home page: the same question to an agent with web search only and to an agent with OmniSeek
  (`assets/demo/compare-{en,zh}-{light,dark}.gif`, with a stacked version for phones). The GIF opens
  on the finished comparison for 3 seconds, so a page that shows only its first frame still shows
  both answers, then plays from the start. It takes the place of the short terminal recording that
  was there before (`assets/terminal-demo-*.gif`, kept in the repo). `docs/compare.md` and
  `docs/compare.zh.md` show all three recorded questions as an infographic, with where each answer
  came from and a 38-second video; the site shows the same infographic and video. Everything on
  screen is cut from `assets/masters/compare-demo-run.json` by `gen_compare_demo.py` and
  `gen_compare_infographic.py`.

### Removed

- The test suite copied from the upstream engine (`tests/`) and the CI jobs that ran it (`smoke`,
  `smoke-windows`). CI now checks what a stranger meets: the package installs, the server starts
  and answers a real MCP handshake on Linux and Windows, and the Docker image boots. A tagged
  release runs the same install-and-boot check before it publishes.

### Fixed

- **The HTTP service on loopback answers its clients.** Every request to `127.0.0.1` or
  `localhost` got `421 Invalid Host header` while `/healthz` said ok.
- **A start prints one line**: how many sources, which optional parts are installed, and how to add
  the others. It used to print about 100 lines of module names ending in "senses online: none".
- **Transcription checks its dependencies before it downloads any audio**, and one message names
  everything missing. The command comes first as the install guide gives it,
  `uv tool install "omniseek[asr]" --with torch --with torchaudio` (a pip line cannot reach a
  `uv tool` install), then the pip steps with the torch build for your platform.
- **Every optional part's install hint leads with uv**, not only transcription's: PDF reading,
  semantic recall, OCR and the logged-in browser sources too. The uv command also names the extras
  already installed, because a second `uv tool install` rebuilds the tool from that command alone
  and would otherwise remove them.
- **Xiaohongshu notes are read in full.** A xiaohongshu.com note link now opens on rednote.com, where
  your logged-in session sees the whole comment thread, replies included. `docs/walled-sources.md`
  now says to log in on rednote.com, where OmniSeek searches and reads.
- **`deploy/profile.example.json` lists `walled.remember_retrievals`** (off), a setting the code
  already read; the template now comes from the engine with the code.
- **The first search after a start no longer waits out its whole time budget** while the semantic
  index warms up: it answers from keyword recall and the live sources, and says so in `_meta.index`.

### Notes

- `[asr]` still does not pull torch. On Linux the default torch wheel bundles CUDA and is about an
  order of magnitude larger than the CPU wheel, so the choice is left to you; `docs/install.md`
  gives the commands.

## [0.2.1] - 2026-09-14

A patch release with one theme: a failure must not come back wearing a success's clothes.

### Fixed

- **A blocked YouTube fetch used to return a page shell with status ok.** The adapter never
  declared the hosts it owns, so the fetcher could not tell "nobody claimed this URL" apart
  from "the adapter that owns it failed", and the request fell through to the generic renderer.
  It now declares them (the same declaration zhihu and xiaomuchong already make), and a generic
  result returned after the owning adapter missed carries `owner_adapter_missed` plus that
  adapter's reason. Found live while reading a video that the caller believed had been read.
- **Captions no longer die with the metadata.** yt-dlp and the captions API are two independent
  egresses, but one yt-dlp exception returned early and the transcript never ran, though the
  transcript is the half worth having. Both are tried now, and a decline requires both to be empty.
- **A YouTube URL is marked both captioned and transcribable.** Marking it captioned-only
  asserted a fact nobody had checked; uploaders do switch captions off, and an agent reading
  that handle would never reach for the path that still works. Handles say what you can do.
- **Transcription no longer guesses at its own failure.** "no audio stream resolved (unsupported
  host?)" was printed for what was really a 403 from a stale yt-dlp, pointing the reader at a
  routing bug that did not exist. The downloader now carries the real reason out.
- **yt-dlp staleness is visible before it breaks something.** The floor moved to 2026.8.19 and
  the YouTube health check reports the installed build's age once it passes 60 days. The pin was
  always a floor and the comment always said to keep it current, but nothing upgraded a deployed
  environment or made its age legible, so it rotted quietly until it failed as an opaque 403.

### Added

- The CDP full-text route now claims `propertyguru.com.sg` and `99.co`, both probed against a
  real browser before being claimed: they render their listing pages in full while plain HTTP
  and the text-proxy fallback each receive an anti-bot challenge instead.

## [0.2.0] - 2026-08-17

The alignment and evidence release: every public claim is now measured, printed at boot, or
tightened to exactly what the code does.

### Added

- **A public benchmark** (`bench/`): six suites mapped one-to-one onto the README's claims,
  54 admitted tasks, each carrying a real recorded run and dated search-resistance evidence
  (named engines, no first-page hit); judges are pure computations, no LLM anywhere; every
  published number ships with a Wilson 95% interval and a two-pass noise band, and there is
  deliberately no aggregate score and no competitor table (the construction evidence is the
  baseline). The MCP-stdio runner exercises the real product surface with an untimed warmup.
  First CI numbers, fresh-install vantage: depth 18/18, scholar graph 21/22, memory contract
  10/10, cross-lingual 0/14. That zero is the honest floor: the cross-lingual sense rides the
  accumulated retrieval memory, so it compounds with use; a fresh install has not lived yet.
- **A weekly source-health feed**, the first per-source health data published by any MCP
  server: every catalog source probed weekly from CI, classified up / degraded /
  rate_limited / down / skipped (credentials-gated sources are skipped, never down; budget
  exhaustion is counted, never silent), published as JSON plus a generated page on the
  `health-data` branch, vantage-labeled.
- **A boot senses report**: the server prints which optional senses are online and which are
  dormant, naming the extra that wakes each. The gap between a bare install and the full
  product is now printed, not discovered.
- **Capability tiers named in the install docs** (Core / Research / Walled) in all three
  languages, with what each extra unlocks.

### Changed

- The privacy promise is strictly verifiable: no OmniSeek cloud, queries travel only as
  direct requests to the sources you enabled, walled credentials stay in your own browser
  and are never seen. Rewritten in en/zh/ja.
- One name per thing, everywhere: persistent retrieval memory plus a typed, source-traced
  evidence graph (README, site, tool descriptions, case study).
- The demo infographic was rebuilt after a four-reviewer fresh-eyes audit: the empty
  "plain search" placeholders became a real surface-answer card sharing the evidence-card
  grammar, each card carries a capability chip, provenance names platforms, hearsay is
  labeled against official guidance, CJK punctuation is fullwidth, and the whole canvas
  now runs on the product's own metaphor: search stops, the seek continues.
- Twenty-seven audited logic breaks repaired across the README, examples, and case study,
  including the GHCR-vs-extras contradiction and the walled tier's missing entry point.
- `server.json` versions now ship aligned in the release commit.

### Fixed

- **The smoke gate is hermetic.** A drifted fixture had let some environments reach the real
  network mid-suite; the patch points now target the live choke point, and a socket plus
  curl_cffi guard makes any non-loopback attempt a loud failure with the call named, on
  every platform, with the guard self-checked at suite start.

## [0.1.3] - 2026-08-16

### Changed

- **Runtime strings no longer speak the private-era operator.** Source descriptions, drill-only
  rationales, and page-watch notes are strings every client reads; nine of them still carried
  the original operator's name or deployment geography. They are re-authored in a neutral
  curation voice at the engine, the mirror's rename table now neutralizes the whole class, and
  a new residue gate makes it unshippable.
- `docs/sources.md`: the source catalog as a generated document, rebuilt by the sync pipeline
  on every engine update so it cannot rot; linked from the README in all three languages.
- `docs/case-study.md` rebuilt as "The second investigation": verbatim outputs from one real
  session (memory stamps, dedup and citation-conflict surfacing, router coverage honesty, a
  live identity ruling, a standing watch), one diagram, and no claim without evidence shown.

## [0.1.2] - 2026-08-16

### Fixed

- **First search on a fresh install could hang forever.** The ranked-search path imported the
  ranking/recall chain (numpy and the vector stack) lazily, on the event-loop thread, during
  the first call, racing the startup shadow probe's own first imports on a worker thread. On
  Windows under MCP-over-stdio that race deadlocked inside numpy's extension init: the call
  never returned, no deadline applied, nothing was logged. Both entrypoints now warm the
  import chain at boot, so no call path ever pays or races a first import. Surfaced by a
  Cline install test; reproduced on a clean venv (faulthandler stack pinned the exact frames)
  and verified fixed with the same probe (endless hang before, a budgeted return after).

## [0.1.1] - 2026-08-16

### Added

- Official MCP Registry ownership markers, so the server can be published as
  `io.github.Battam1111/omniseek`: an `mcp-name` marker in the README (which is the PyPI long
  description) and the `io.modelcontextprotocol.server.name` OCI label on the GHCR image.
- `server.json` for the registry: PyPI + GHCR packages, streamable HTTP transport at
  `http://localhost:8765/mcp`.

### Changed

- The package root (`src/omniseek/__init__.py`) now carries the product's own description (the
  raw sync shipped the pre-brand internal framing), and the sync script re-authors it from
  `pyproject.toml` on every run, so its `__version__` can never drift from the released version.

## [0.1.0] - 2026-08-16

The first public release.

### Fixed

- **The job scheduler now starts in docker and any plain checkout.** Two deploy-shaped
  assumptions silently killed it for public users: the heartbeat identity insisted on a
  git-archive-substituted commit hash, and the host boot id shelled out to macOS `sysctl`.
  A stranger's `docker compose up` therefore ran with no sensor schedules, no source-health
  lane, no curator tick, announced only by one boot warning. Identity now falls back to a
  deterministic 40-hex fingerprint of the package sources (the strict validator stays for
  the release path), and the boot id falls back to Linux `/proc/sys/kernel/random/boot_id`.
  Same frozen heartbeat schema, no contract bump.
- Pinned `mcp[cli]>=1.0.0,<2`. mcp 2.0 (2026-08) removed `mcp.server.fastmcp`, so a FRESH
  install (docker build, new venv) died at import while every existing venv kept working.
  CI's docker-boot job caught it on the rename push; reproduced red and verified green in a
  clean venv before pinning.

### Changed (brand on runtime surfaces)

- No runtime-visible string speaks the project's pre-brand internal vocabulary anymore:
  server instructions and tool descriptions (strings every MCP client reads) now say
  OmniSeek, the boot log line says OmniSeek, identity errors dropped their old prefix, and
  the outward User-Agent token is `OmniSeek/1.0`. The old wording survives only in code
  comments that never render, and the mirror's residue gate rejects it on any surface a
  reader sees, so it cannot come back.

### Changed

- README and `docs/examples.md` rebuilt around one real investigation (five walls: language,
  login, comment depth, audio, pixels; a policy-change question with no company in the blast
  radius) with verbatim outputs, mermaid diagrams for the chase and the coauthor graph, and a
  full-column demo figure localized per README language (en/zh/ja), light and dark.
- Literal source counts removed from all docs and assets. The catalog grows (and prunes)
  through the curator pipeline, so any hard number is born stale; the server already computes
  live counts at startup, and prose now sells the mechanism instead.
- Root decluttered: `bootstrap.sh` -> `scripts/bootstrap.sh` (now runnable from any CWD),
  `profile.example.json` -> `deploy/profile.example.json`, every reference updated. The
  shipped Claude Code skill is linked from the README instead of sitting undiscovered.

### Changed (BREAKING: the project is renamed penumbra -> OmniSeek)

- Every namespace follows the name: the package is `omniseek`, the tools are `omniseek_*`, the
  env vars are `OMNISEEK_*`, runtime state lives in `~/.omniseek`, the service and compose files
  say `omniseek`. No compatibility aliases: the project has never been public, so there is no one
  to break.
- New visual identity (the deep O; see `docs/BRAND.md`), new README, and a new real-output
  examples page (`docs/examples.md`).

### Changed (BREAKING: the tool surface was re-derived from first principles)

- 34 tools + 5 prompts fused into **15 tools + 1 prompt** (one verb per irreducible intent):
  `penumbra_sources` (absorbs `penumbra_list_sources` + `penumbra_health_check`),
  `penumbra_search` (absorbs `penumbra_search_ranked`, the old raw `penumbra_search`, and
  `penumbra_fetch` as the drill idiom `sources=["<one>"], raw=True, full=True`),
  `penumbra_read` (absorbs `penumbra_add_url` + `penumbra_read_document`),
  `penumbra_view` (absorbs the three vision tools), `penumbra_sensor` (absorbs the four
  sensor CRUD tools), `penumbra_curator_view` + `penumbra_curator_act` (absorb the twelve
  curator tools; every safety gate preserved), and `investigate(target, shape)` (absorbs the
  five investigation prompts).
- Time semantics unified to two axes on the retrieval verbs: `wait_s` (patience budget,
  replaces `deadline_s` / `timeout_s` / `return_after_s`) and `staleness`
  (`fresh` | `cached_ok` | `cache_only`, replaces the `fresh` / `cache_only` booleans).
- `independence_score` removed: read the raw dedup facts (`corroboration`, `also_in`,
  `merge_basis`) and judge; signal conflicts now detected inside the dedup merge (same work,
  different sources) instead of across unrelated results.

### Added

- **The unified graph (P1)**: `penumbra_graph` with `find` / `stats` / `neighborhood` views
  over the relation memory that rides the recall index; document nodes and same-work identity
  edges are live from day one, entity kinds fill as later phases ship. Identity is an
  evidence-carrying edge under `conservative` | `working` | `exploratory` collapse policies.
- **Retrieval-anchored thin memory (P2.0)**: every retrieved doc from a non-indexed source
  leaves a thin graph row (title + url + fingerprint + external ids, never content), so the
  retrieval history is complete; every search stamps per-doc `seen_before` / `first_seen_at`.
  Walled sources stay out by default (`walled.remember_retrievals`, an operator-privacy line).
- **Academic entities on the wall (P2)**: the citation mapper and paper enrichment become graph
  write taps minting work / person / topic / venue nodes and cites / authored / about /
  published_in edges. Vocabulary is declared per tap (vocabulary-by-minting) and a test
  tripwire bounds actual data to the declared union.
- **Relations taps + the judgment channel (P3)**: the people tools mint person / institution
  nodes and coauthored / affiliated edges (plus same-name split candidates as alignment
  edges); `penumbra_graph` gains `between` (bounded connection paths) and `voices` (the
  independence counter, with an honest `unresolved` bucket); new `penumbra_ruling` tool
  records / lists / retracts identity rulings the `working` policy applies at read time.
- **The event layer (P4)**: sensor runs mint `observed` edges from the run diff (a no-news run
  mints nothing); the dedup conflict detector mints `conflicts` edges carrying the signal name
  and kind (so engagement-count noise is filterable); `penumbra_graph` gains `since`, the
  accretion log around a node (stored edges only, tier and method visible, no collapsing).
- **Alignment candidates as a view, not writes (P5)**: `penumbra_graph` gains `similar`, the
  vector-nearest doc candidates for an anchor doc, derived at query time from the live vector
  index (nothing stored, so an embedding-model upgrade upgrades every answer). Top-k by rank,
  no scores, and no collapse policy ever includes embedding proximity: candidates are
  proposals for your judgment, recorded via `penumbra_ruling`.
- **Sensors run in-process (P6)**: the HTTP service ticks its own scheduler (15 min; `hourly` |
  `daily` | `weekly`, unknown = daily), so sensors run because they exist: no cron to install,
  no separate runner script (the old standalone cron path is deleted; scheduled runs now
  accrete memory exactly like manual ones). Optional `notify` pushes on new results.
- **`penumbra_graph` stable ABI (P6, BREAKING)**: the graph verb is now
  `penumbra_graph(view, args)`: views live in a registry, per-view arguments are validated by
  signature introspection (a wrong argument names the view's real parameters), calling with no
  view returns the live view catalog, and the tool schema never changes again as views grow.
- **Divergence by rank, not gate (P7)**: the same-work signal-conflict detector no longer
  applies a 1.5x threshold; it measures every divergence, ranks by ratio (magnitudes; a sign
  flip or zero-vs-nonzero is unbounded), keeps the top-3 per doc, and carries the ratio in the
  stamp and the `conflicts` edge. What counts as material is the reader's call.
- **Thin rows embed their titles (P7)**: docs from non-indexed sources get title embeddings at
  mint time (plus a bounded self-converging catch-up in the writer's idle cycles), so `similar`
  ranks across the whole retrieval history, not just the indexed subset; `stats` reports the
  coverage gauge (`document_thin_embedded`). The thin vectors never feed search's recall arm.

- **Self-maintenance runs in-process (P9)**: the sensor scheduler generalized into a job
  registry (`every:Ns` | `daily@HH:MM` | `weekly@ddd-HH:MM` | `monthly@D-HH:MM`), and the
  server's own upkeep (source health probing, log rotation, the curator's monthly
  evidence pass, the weekly source audit, an optional digest) now rides it as declarative
  rows with per-job wall-clock budgets and a heartbeat file: no cron to install for any of
  it. Jobs can be toggled per deployment via `profile.json` (`jobs: {"<name>": true|false}`).

- **Any MCP server wraps as a source (P10)**: declarative rows gain `transport: "mcp"` (same
  row table, same field_map / facets / cache / admission vocabulary; `tools/call` instead of
  GET, via a hand-rolled streamable-HTTP client, httpx-only, zero new dependencies). Because a
  wrapped server lands as an ordinary source, every memory mechanism (thin rows, seen_before,
  conflict ratios, similar) applies to it with zero new code, and each wrapped server still
  earns its slot through the admission razor per server. Auth headers, when needed, live in
  `~/.penumbra/credentials/mcp_<name>.json`.
- **Foundry-grade curator packets (P10)**: a candidate submission can carry a working draft
  artifact ({row, fixture, probe_summary}); the packet surfaces it and `stage_commit` renders
  the draft as the ready-to-paste row, so the judge reviews a WORKING source instead of a host
  name. The first row admitted this way ships in the catalog: `context7` (Upstash's live
  library-docs registry; explicit-only, its anonymous quota honestly encoded in the row).

- **Typed relation statements (P8)**: `penumbra_statement` records directed agent judgments
  (`src`, `dst`, free `type`, required `note`, optional provenance `doc`) as declarative state
  beside the identity rulings; they project in `neighborhood` / `between` / `since` under
  `working` and `exploratory`, never `conservative`, and never enter the mechanical store.
  Identity types are refused (that is `penumbra_ruling`'s job), `voices` deliberately ignores
  statements, and endpoints may name entities no source ever minted (label-keyed ids are
  self-describing and findable). Nothing is ever extracted by code: the reading agent judges,
  the graph projects.

- **`_meta` goes lean (P11, shape change)**: search `_meta` now carries only THIS query's
  information. The full excluded-sources reason map (deployment-static, repeated on every
  search) is replaced by `excluded_count`, with the query-aware `excluded_relevant` unchanged
  and the full catalog one call away via the roster's `explicit_only_reason`; the fast/slow
  source name lists become counts inside `progressive` (whose `timed_out` keeps its actionable
  name list, as do `empty` and `truncated`). Also: every ranked result now ALWAYS carries
  `seen_before` (true|false, never absent; a first-time doc reads false with a null
  `first_seen_at`); gather failures caused by a wrong argument now include a hint naming the
  tool's real parameters; walled sources whose payloads carry no timestamp keep `date: null`
  honestly (never approximated).

- PyPI publish planned (it later landed as `pip install omniseek`).

## [0.1.0-alpha] (internal; never published)

### Added

- Initial release: a self-hosted deep-retrieval MCP server.
- A curated source catalog spanning independent upstreams, classified by access tier (free / keyed / walled / circumvention).
- MCP tool surface: `penumbra_search`, `penumbra_search_ranked`, `penumbra_fetch`, `penumbra_list_sources`, `penumbra_add_url`, paper + citation tools, people + organization tools, document + vision reading, audio transcription, health check, and a self-iterating source curator.
- Token-gated loopback HTTP transport; SSRF guard; sandboxed document inbox.
- Apache-clean core install; opt-in extras (`pdf` / `asr` / `recall` / `ocr` / `walled`).
- One-command Docker self-host and a non-Docker bootstrap path.
