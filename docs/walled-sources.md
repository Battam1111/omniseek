# Sites behind a login: bring your own browser

<sub>[OmniSeek](../README.md)&nbsp;·&nbsp;[Configuration](configuration.md)&nbsp;·&nbsp;[Tools](TOOLS.md)&nbsp;·&nbsp;[Patterns](patterns.md)&nbsp;·&nbsp;**Sites behind a login**&nbsp;·&nbsp;[Brand](BRAND.md)</sub>

Some of the richest corners of the web sit behind a **login**: Xiaohongshu, Zhihu,
Douban's groups, and other platforms that no search engine indexes and no public API exposes. OmniSeek can
reach them, but only on **your** behalf, through **your** logged-in browser. This guide explains the
model and the setup.

> Sites behind a login are **OFF by default**. They are the advanced, bring-your-own-account setup. You opt
> in deliberately (see [Enable the source](#5-enable-the-source)), and you are responsible for
> using each platform within its Terms of Service in your jurisdiction. See [SECURITY.md](../.github/SECURITY.md).

---

## The trust model (read this first)

OmniSeek **never sees your password**. It does not store your credentials, and it does not log in
for you. Instead:

1. **You** run a real Chrome/Chromium on your own machine with remote debugging enabled.
2. **You** log into the platform in that browser, once, by hand.
3. OmniSeek connects to that browser over the **Chrome DevTools Protocol (CDP)** and drives it to
   read what your logged-in session can already see.

Your session lives in the browser's own profile directory on your disk. Nothing credential-bearing
ever enters OmniSeek's process, its cache, or this repository. If you close the browser or log out,
OmniSeek simply can't reach that source until you log back in. This is the same posture as a person
opening a tab: OmniSeek reaches only what you, the account holder, are already entitled to see.

**Until you allow it, no browser is touched**, not even one that already listens on a port OmniSeek knows. Once
you do, OmniSeek opens tabs of its own and closes those; yours stay as they are.

---

## How it works

```
   your account                  a Chrome you run                    OmniSeek
  ─────────────       log in     ───────────────       CDP        ─────────────
  rednote.com      ──────────▶   --remote-debugging   ◀────────   site adapter
  (your session)   (you, once)   --port=9223          connect     (omniseek_search, one named source)
                                  (session on disk)
```

Each such platform is read by an **adapter** that connects to a CDP endpoint on a fixed local
port. Some platforms get their **own** Chrome (their own port + profile) so that one account's
activity never bleeds into another's, and so per-account anti-ban pacing stays isolated.

---

## Setup

### 1. Add the `walled` extra

It brings the library that talks to your Chrome, and no browser of its own:

```bash
uv tool install "omniseek[walled]"
```

Name every other extra you use as well, for example `"omniseek[pdf,walled]"`: a second `uv tool install` replaces
the first. You need Google Chrome (or Chromium) on the same computer.

### 2. Know which port a source uses

| Source(s) | Port | Why |
|-----------|------|-----|
| Zhihu, Yipin Sanfendi, Douban groups, Xianyu | **9222** | one browser holds all of these logins |
| Xiaohongshu (log in at rednote.com) | **9223** | a browser of its own: this site is the quickest to notice too many visits, so it is read strictly one page at a time |

YouTube, WeChat articles and the job pages of ByteDance and Feishu need no login and no browser. **Discord** uses a
bot token (see [Configuration](configuration.md#sources-that-need-an-api-key)). To follow WeChat accounts beyond
the well-known ones, see [wewe-rss-self-host.md](wewe-rss-self-host.md).

### 3. Open a browser on that port

This is a Chrome of its own, with nothing of your everyday one in it. (Chrome does not open the port for your
everyday profile, so the folder in `--user-data-dir` has to be a different one. Keep it the same each time: your
login lives there.)

Windows (PowerShell):

```powershell
& "$env:ProgramFiles\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="$env:USERPROFILE\.omniseek\chrome-9222" https://www.zhihu.com
```

macOS:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222 --user-data-dir="$HOME/.omniseek/chrome-9222" https://www.zhihu.com
```

Linux:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.omniseek/chrome-9222" https://www.zhihu.com
```

For Xiaohongshu use `9223`, the folder `chrome-9223`, and `https://www.rednote.com`. It is read through
rednote.com, its international site (the same account works there): OmniSeek searches there and opens every note
there, xiaohongshu.com links included, so a login on xiaohongshu.com alone is not used.

### 4. Log in, once

In the window that opens, log into the platform by hand (scan the QR code, enter your credentials,
solve any challenge). Leave the browser **running**. Your login stays in that folder, so you only do
this again when the platform ends your session.

### 5. Enable the source

These sites are off until you opt in. In `~/.omniseek/profile.json` (make the file if it is not there):

```json
{
  "walled": {
    "enabled": true,
    "bring_your_own": {
      "xiaohongshu": { "note": "my own account, logged in on port 9223" },
      "zhihu":       { "note": "my own account, logged in on port 9222" }
    }
  }
}
```

Both parts are needed. `enabled: true` is your explicit acknowledgment that you accept operator responsibility
for these sources (see [SECURITY.md](../.github/SECURITY.md)). List under `bring_your_own` the sources you have
logged in for; the rest stay off. If you have logged in for all of them and want them all, write
`"bring_your_own": true` instead of the map. Then restart your AI app.

**Where "off by default" is enforced.** Not by this document: by
`profile.is_source_enabled()` in `src/omniseek/core/profile.py`, which denies any source whose
stability is `walled` unless it finds both `walled.enabled` and a `bring_your_own` opt-in. The deny
applies **with or without a profile file**, so a fresh install that has configured nothing reaches
no site behind a login at all. A source that is off is not asked by any way in: named alone, named among
others, or through the address of a page. The answer says so, and how to switch it on.

### 6. Use it

Sites behind a login have no tool of their own: once you turn one on, the same `omniseek_search`
call runs through your own logged-in browser.

These sites run only when you name them: they never join the broad fan-out (they are slow and
account-rate-sensitive). Name one directly:

```
omniseek_search(query="深圳 租房 经验", sources=["xiaohongshu"], raw=True, full=True)
```

---

## Anti-ban and sessions

Platforms watch for automation. OmniSeek is conservative by design, and you should be too:

- **Serial per browser.** Calls to one Chrome are strictly serialized (one flow at a time). This is
  deliberate: two parallel same-site searches on one account trip flood-control and silently return
  nothing. Correctness over speed.
- **One account per isolated Chrome.** Don't point two accounts at the same port, and don't drive one
  account from many machines at once.
- **Keep it human-paced.** The defaults already insert human-like delays. Don't lower them to chase
  throughput on a sensitive account.
- **When your login ends.** The search says so: the source is listed under `failed` with the reason (a login
  page, a robot check, no browser on the port). Bring that browser to the front and log in again.

Advanced: set `OMNISEEK_CDP_POOL=1` to keep a persistent CDP connection per browser (lower per-call
latency, at the cost of a held connection). Off by default.

---

## Legal posture

Reading a site behind a login means: content behind a login you have a **right** to,
read with a credential **you** hold, to obtain access **you** are already entitled to. It crosses no
access control you are not authorized to be on the far side of.

It is **not** circumvention: it crosses logins you hold, not access controls you are
not authorized to pass. Sources that defeat a paywall, break a rate-limit, or decrypt a protected
response fall under the separate **circumvention** level, which is off by default and absent from
the shipped catalog. The framework supports circumvention-class adapters as opt-in sources that run only
when named, for deployers who choose to build or enable them; the legal judgment is theirs. See
[configuration](configuration.md), [SECURITY.md](../.github/SECURITY.md), and [NOTICE](../NOTICE).

---

## Troubleshooting

The answer of a search names each source that could not be read, and why. The usual reasons:

| What it says | What to do |
|---------|-----|
| The source is not switched on | Both `enabled` and an entry under `bring_your_own` are needed (step 5), then a restart of your AI app |
| No browser on the port | Open one with the command in step 3, and leave it open |
| The page asks for a login, or shows a robot check | Go to that browser window, log in or pass the check by hand, and search again |

| Something else | Cause and fix |
|---------|-----|
| The command in step 3 opens a window, but the port stays closed | A Chrome with the same folder was already running, and the new command only opened a tab in it. Close that Chrome completely, then run the command again |
| It works a few times and then stops | The site noticed too many visits. Leave it alone for a few hours |
| It asks you to log in every time | The folder in `--user-data-dir` changes between runs. Use the same one each time |

---

<div align="center"><sub><a href="../README.md">← back to the README</a></sub></div>
