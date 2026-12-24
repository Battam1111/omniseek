# Contributing to OmniSeek

Thanks for helping grow OmniSeek. It is a self-hosted, general deep-retrieval MCP: a catalog of
sources an agent can search for depth the open web can't give. The bar for a new source is high on
purpose (see below); the bar for fixing a decayed one is low (please do).

## Setup

```bash
python -m venv .venv && . .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e .
omniseek doctor                                  # tries every part, and says what to do about what fails
omniseek serve                                   # runs it over HTTP; curl http://127.0.0.1:8765/healthz
```

Everything in the core install has a permissive license. The optional extras carry their own (see
[NOTICE](../NOTICE)): `pip install -e '.[pdf,asr,walled]'`.

## The admission razor (for a NEW source)

In short: a new source has to find something plain web search doesn't.

A source earns a slot only if its acquisition MODE beats plain web search, not by duplicating prose
the open web already returns. The modes:

- STRUCTURE: structured data web search can't cleanly return (citation graph, filings, an answer body).
- UNWALL: content behind a login the operator has a right to (conservative; their own account).
- TRANSCRIBE: speech/audio the agent can't otherwise read.
- RECALL: a longitudinal/monitored stream the open web forgets.
- MONITOR: a named, watchable per-entity feed.

If the candidate is "another general web page" with no mode edge, it will be rejected no matter how
easy it is to build. Fewer, sharper sources over a long tail of redundant ones.

## Adding a source (simplest shape wins)

1. Flat JSON API: a row in `sources.json` via the declarative adapter (zero `.py`).
2. RSS/Atom: the RSS base + a thin `*_source.py`.
3. Coded `BaseScrapeAdapter` when the flat boundary is crossed (signed requests, pagination, fan-out).
4. Walled (login/anti-bot): `sources/walled/<name>_source.py` via the shared CDP Chrome. Mark it
   `explicit_only` so the broad fan-out skips it, and `needs_credentials` if it needs a logged-in session.

Declare facets as CLASS ATTRS (`kind`, `domains`, `regions`, `modes`); never hand-edit `facets.json`.
Never fabricate fields or signals: a field the source doesn't provide is absent, not guessed.

## Legal + safety (read before adding a walled or scrape source)

- Respect each site's Terms of Service and robots. A source that requires defeating access controls
  (decrypting an encrypted response, breaking a paywall you have no right to) is NOT accepted into the
  default pack: keep such adapters `explicit_only` and document the legal posture. See
  [SECURITY.md](SECURITY.md).
- OmniSeek fetches as the OPERATOR's own agent. The deployer is responsible for using it within the law
  and the sites' terms in their jurisdiction.
- Never commit credentials, tokens, cookies, or personal data. State lives in `~/.omniseek`, never in-tree.

## Pull requests

- `python -m compileall src` is clean, and `omniseek doctor --sources --only <name>` says your source answers.
- No em-dash in human-facing text (use colon, comma, period, or parens).
- One source (or one fix) per PR where practical; explain the mode edge in the description.

## Layout

```
src/omniseek/
  cli.py               the `omniseek` command: setup (clients.py) · doctor.py · keys.py · serve
  server.py            MCP tool surface (omniseek_* tools)
  serve_http.py        HTTP transport (token-gated, loopback-default)
  core/                retrieval engine: fetcher · rank · normalize · cache
                       profile · _netguard (SSRF) · enrich · asr · curator
  core/sources/        adapters: api/ · scrape/ · walled/
```
