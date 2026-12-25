# Configuration

<sub>[OmniSeek](../README.md)&nbsp;·&nbsp;**Configuration**&nbsp;·&nbsp;[Tools](TOOLS.md)&nbsp;·&nbsp;[Patterns](patterns.md)&nbsp;·&nbsp;[Sites behind a login](walled-sources.md)&nbsp;·&nbsp;[Brand](BRAND.md)</sub>

OmniSeek needs none of this for a first run. With nothing configured, every public source is on and every
source that needs a login is off. This page is for when you want more.

- [Sources that need an API key](#sources-that-need-an-api-key)
- [How many tools your app gets](#how-many-tools-your-app-gets)
- [Choosing sources: the profile](#choosing-sources-the-profile)
- [Following researchers](#following-researchers)
- [Sites behind a login](#sites-behind-a-login)
- [Wrapping an MCP server as a source](#wrapping-an-mcp-server-as-a-source)
- [Advanced](#advanced)

After any change here, restart your AI app: a running one has read its settings already.

---

## Sources that need an API key

Almost everything that is on by default works without a key. A source that cannot is not asked, and the search
says so by name, so an empty answer never means "no key".

```bash
omniseek key              # the keys there are: what each is for, where to get it, whether you have it
omniseek key openalex     # paste one; it is saved and tried at once
omniseek key --check      # try every key you have saved
```

(With Docker: `docker exec -it omniseek omniseek key openalex`.)

These make a difference in ordinary searches:

| Key | What it gives you | Where to get it |
|---|---|---|
| `openalex` | Ten times as many paper searches and citation maps a day, and the AI labs' papers in every broad search | <https://openalex.org/settings/api-key> |
| `semantic_scholar` | No more refusals at busy hours | <https://www.semanticscholar.org/product/api#api-key-form> |
| `brave` | LinkedIn posts, X, Quora, Glassdoor, Blind, Zhihu, Xiaohongshu, 1Point3Acres, HardwareZone, Maimai and Nowcoder, found through Brave's web search when you name them, and all of Reddit | <https://api-dashboard.search.brave.com/app/keys> (the first $5 of each month are free, about 1,000 searches; it asks for a card) |
| `github` | Code search, your own stars, and higher limits | <https://github.com/settings/tokens> (no permission needed) |
| `bluesky` | Posts on Bluesky | <https://bsky.app/settings/app-passwords> |
| `core` | Full texts of open-access papers | <https://core.ac.uk/services/api> |
| `podcastindex` | Search across podcasts | <https://api.podcastindex.org/signup> |
| `stackexchange` | 10,000 questions a day on Stack Overflow and its sister sites instead of 300 | <https://stackapps.com/apps/oauth/register> |
| `openreview` | Reviews and forums that ask for an account | <https://openreview.net/signup> |

These are for sources you name yourself: `adzuna` (job ads, free), `artificial_analysis` (scores and prices of AI
models, free), `uk_companies_house` (company filings, free), `cubox` (what you saved in Cubox) and `exa` (search
through Exa, billed by the search).

**By hand.** Each key is one file, `~/.omniseek/credentials/<key>.json`, outside any project so that it is never
committed. `openalex.json`, for example, holds `{"api_key": "..."}`. `OPENALEX_API_KEY` and `S2_API_KEY` in the
environment work too.

**Discord** needs a bot of your own with the Message Content Intent switched on
(<https://discord.com/developers/applications>), invited to the servers you want to read. `omniseek key discord`
asks for its token; from then on every channel the bot can see is read when you name `discord_communities`. To
read only some, add them to `~/.omniseek/credentials/discord.json`:

```json
{
  "bot_token": "...",
  "channels": [{ "server": "My lab", "guild_id": "...", "channel_id": "...", "label": "research" }]
}
```

### A contact address

Crossref, SEC and Unpaywall serve requests faster when they carry an e-mail address. Set
`OMNISEEK_CONTACT_EMAIL`, or save `{"email": "..."}` as `~/.omniseek/credentials/contact.json`. Without one
OmniSeek sends a placeholder.

## How many tools your app gets

| Set | Tools |
|---|---|
| `core` | the seven everyday ones: search, read, view, transcribe, sources, gather, sensor |
| `research` | those, plus paper maps, people and institutions |
| `full` | all eighteen |

`omniseek setup` gives a new connection `core`; `omniseek setup --toolset research` or `--toolset full` changes
that. In a configuration you wrote yourself, set `OMNISEEK_TOOLSET` in the connection's environment. Without it a
server lists all eighteen. Read-only tools that are not listed still run through `omniseek_gather`.

## Choosing sources: the profile

One file, `~/.omniseek/profile.json`, says what differs from the defaults. It does not exist until you make it;
[`profile.example.json`](../deploy/profile.example.json) shows every part (the Docker image starts with a copy).
Write only what you change:

```jsonc
{
  "sources": {
    "default_enabled": true,      // every public source on unless disabled below
    "disable": ["glassdoor"],     // drop sources by name
    "enable":  []                 // turn on a source the defaults leave out
  },
  "groups": {
    "disable_domains": ["jobs"],  // drop whole areas, regions or kinds
    "disable_regions": []
  }
}
```

`omniseek doctor` says when the file cannot be read. `OMNISEEK_PROFILE_PATH` moves it.

### Access levels

Every source declares an access level (the `access_tier` field), which says on what footing it is read:

| Level | What it is | By default | You provide |
|------|------------|---------|-------------|
| `free` | public, no key | **on** | nothing |
| `keyed` | needs an API key | on once the key is there | the key |
| `walled` | content behind a login you are entitled to | **off** | your own logged-in browser |
| `circumvention` | defeats an access control | **off**, and none is in the catalog | your own adapter and legal judgment |

## Following researchers

The `researcher_watch` source lists new papers by people you follow. It starts with a small list of machine
learning researchers; your own replaces it. Save it as `~/.omniseek/credentials/researcher_watch.json`:

```json
[
  { "name": "Yoshua Bengio", "note": "Mila", "openalex_id": "A5086198262" }
]
```

The id is the last part of the person's page on <https://openalex.org>; `omniseek_resolve_identity` finds it too.

## Sites behind a login

Xiaohongshu, Zhihu, and other login-only platforms are read through a browser **you** run and log into; OmniSeek
never sees your password. They are off until you opt in, per source. See
**[Sites behind a login](walled-sources.md)**.

## Wrapping an MCP server as a source

Any external MCP server (streamable HTTP) can become an ordinary source with **one declarative
row** in `src/omniseek/core/sources/sources.json`: set `"transport": "mcp"`, the server's
`endpoint`, the retrieval `tool` to call, a `params_template` for its arguments (`{query}` /
`{limit}` slots; a value that is exactly `"{limit}"` is passed as an integer), and the usual
`results_path` + `field_map` over the tool's result. Everything else (caching, ranking, facets,
routing, the memory that accretes from results) works exactly as for an http row. If the server
needs auth, put its headers in `~/.omniseek/credentials/mcp_<name>.json`
(`{"headers": {...}}`); a `needs_credentials` row without the file is not asked.
A wrapped server is admitted like any source: it must beat plain search per the contributing
razor, judged per server. The row schema is documented in `core/sources/_declarative.py`.

## Advanced

<details>
<summary><b>Finding by meaning</b> (the <code>recall</code> extra)</summary>

<br>

What a search brings in is always searchable by its words. With the `recall` extra it is also found by meaning,
across languages. It needs a model on your computer: install the extra (see [Install](install.md#optional-extras)),
then run `omniseek doctor`, which prints the command that fetches the model (`Qwen/Qwen3-Embedding-0.6B`, 1.2 GB)
into `~/.omniseek/models/qwen3-embedding-0.6b`. It is the same model on ModelScope, should Hugging Face be out of
reach. Without the extra or the model, search by words goes on as before.

The extra is meant for a computer with an Apple chip or an Nvidia GPU. Without one the processor does the work,
in the background, behind everything else you run, with about 3 GB of memory. What one search brings in takes it
half an hour to an hour, so the newest finds come first.

</details>

<details>
<summary><b>Transcription</b> (the <code>asr</code> extra)</summary>

<br>

Install the `asr` extra and PyTorch (see [Install](install.md#podcast-and-video-transcription)); there is nothing
to download by hand. The first call fetches the speech model, about 0.9 GB, from ModelScope into
`~/.cache/modelscope`. `MODELSCOPE_CACHE` moves it.

</details>

<details>
<summary><b>Circumvention</b> (legal posture)</summary>

<br>

The `access_tier` field classifies every source by legal posture: `free`, `keyed`, `walled`, and
`circumvention`. The first three ship in the default pack; circumvention does not.

A circumvention source is one that **defeats an access control** (decrypts an encrypted response,
circumvents a paywall, bypasses a rate-limit enforcement). The engine's classifier
(`_CIRCUMVENTION_RE`) automatically marks any adapter whose reason for staying off by default
mentions these patterns. No circumvention-class source ships in the public catalog.

**Why the category exists**: the framework is designed so that deployers who choose to build or
contribute circumvention-class adapters can do so as opt-in sources that run only when named, gated
behind the same profile consent mechanism as sites behind a login. The project does not ship them by default,
but it does not reject the category: the deployer's jurisdiction, legal counsel, and Terms of
Service obligations determine what is appropriate for their deployment.

**Legal responsibility**: if you build, install, or enable a circumvention-class source, you are
responsible for compliance with the laws and platform terms in your jurisdiction. OmniSeek provides
the classification framework and the opt-in gate; the legal judgment is yours. See
[SECURITY.md](../.github/SECURITY.md).

</details>

<details>
<summary><b>Environment variables</b></summary>

<br>

Set them in the connection's environment (`env` in the block your app keeps), or before `omniseek serve`.

| Variable | Default | Purpose |
|----------|---------|---------|
| `OMNISEEK_TOOLSET` | `full` | which tools are listed: `core`, `research` or `full` |
| `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, `NO_PROXY` | the system's proxy | see [Proxies](install.md#proxies) |
| `OMNISEEK_PROFILE_PATH` | `~/.omniseek/profile.json` | move the profile |
| `OMNISEEK_CONTACT_EMAIL` | a placeholder | contact address for Crossref, SEC and Unpaywall |
| `OPENALEX_API_KEY`, `S2_API_KEY` | none | the OpenAlex and Semantic Scholar keys, instead of a file |
| `OMNISEEK_DOC_ROOTS` | the inbox, `~/.omniseek/inbox` | more folders `omniseek_read` may read files from: full paths, separated by commas |
| `OMNISEEK_HTTP_HOST` | `127.0.0.1` | the address `omniseek serve` listens on; the container sets `0.0.0.0` behind a loopback port map |
| `OMNISEEK_HTTP_PORT` | `8765` | its port |
| `OMNISEEK_CDP_POOL` | off | `1` keeps one connection open per logged-in browser |
| `OMNISEEK_ALLOW_NETS` | none | extra address ranges OmniSeek may connect to (it refuses private ones) |

</details>

---

<div align="center"><sub><a href="../README.md">← back to the README</a></sub></div>
