"""Put a walled source's login QR in front of the operator instead of a VNC session into the host machine.

A walled source that lost its login needs the operator's phone: the site sends a code to the account's
number, or shows a QR that its app scans. VNC over the relay is slow, so this opens the
site's login box in the source's own login browser (the profile OmniSeek reads with), saves it as a
PNG he can scan, and keeps the tab open until the scan logs that browser in.

    python -m omniseek.core.login_qr {xiaohongshu,zhihu,xianyu} --out PATH [--wait SECONDS]

Prints one JSON line when the PNG is written ({"qr": PATH}) and one when it ends
({"logged_in": true|false, "waited_s": N}); exits 0 only when the browser ends up logged in.
Whoever's app scans the code is the account OmniSeek gets: xianyu is scanned with the 闲鱼 app of
OmniSeek's own small account, never the main one."""
from __future__ import annotations

import argparse
import json
import sys
import time

# A logged-out search page opens the login box by itself.
_XHS_LOGIN_PAGE = "https://www.rednote.com/search_result?keyword=%E5%B0%8F%E7%BA%A2%E4%B9%A6&type=51"
_XHS_BOX = ".login-container, [class*='LoginModal']"
# Leaves for next= as soon as the browser is logged in.
_ZHIHU_SIGNIN = "https://www.zhihu.com/signin?next=%2F"
# The home page opens the passport login box by itself while logged out.
_XIANYU_HOME = "https://www.goofish.com/"
_XIANYU_BOX = "iframe[src*='passport'], iframe[src*='login']"


def _say(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _shoot(page, box, out: str) -> None:
    page.wait_for_timeout(2_000)  # the QR image arrives after the box
    (box if box is not None else page).screenshot(path=out)
    _say({"qr": out})


def _box(page, selector: str):
    box = page.locator(selector).first
    try:
        box.wait_for(state="visible", timeout=20_000)
        return box
    except Exception:  # noqa: BLE001 -- no box: logged in already, or the page changed
        return None


def _until(page, wait_s: int, logged_in, between=None) -> dict:
    start = time.time()
    while time.time() - start < wait_s:
        page.wait_for_timeout(2_000)
        if logged_in():
            return {"logged_in": True, "waited_s": int(time.time() - start)}
        if between is not None:
            between()
    return {"logged_in": False, "waited_s": int(time.time() - start)}


def xiaohongshu(out: str, wait_s: int) -> dict:
    from omniseek.core.sources.walled import xiaohongshu_source as xhs
    from omniseek.core.sources.walled._cdp import cdp_call

    def flow(page):
        page.goto(_XHS_LOGIN_PAGE, wait_until="domcontentloaded", timeout=30_000)
        box = _box(page, _XHS_BOX)
        if box is None and not xhs._login_wall(page):
            return {"logged_in": True, "waited_s": 0}
        _shoot(page, box, out)
        return _until(page, wait_s, lambda: not xhs._login_wall(page))

    return cdp_call(flow, timeout=wait_s + 90, cdp_url=xhs._XHS_CDP_URL)


def zhihu(out: str, wait_s: int) -> dict:
    from omniseek.core.sources.walled._cdp import DEFAULT_CDP_URL, cdp_call

    def left_signin(page) -> bool:
        u = page.url or ""
        return "zhihu.com" in u and "/signin" not in u and "/login" not in u

    def flow(page):
        page.goto(_ZHIHU_SIGNIN, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(3_000)
        if left_signin(page):
            return {"logged_in": True, "waited_s": 0}
        _shoot(page, None, out)
        return _until(page, wait_s, lambda: left_signin(page))

    return cdp_call(flow, timeout=wait_s + 90, cdp_url=DEFAULT_CDP_URL)


def xianyu(out: str, wait_s: int) -> dict:
    from omniseek.core.sources.walled import xianyu_source as xy
    from omniseek.core.sources.walled._cdp import DEFAULT_CDP_URL, cdp_call

    def flow(page):
        seen = {"ret": "", "reloaded": False}

        def on_resp(r):  # the page asks loginuser.get on every load; its ret says logged in or not
            try:
                if f"/h5/{xy._API_LOGIN}/" in (r.url or ""):
                    seen["ret"] = xy._ret(json.loads(r.text()))
            except Exception:  # noqa: BLE001
                pass

        page.on("response", on_resp)
        page.goto(_XIANYU_HOME, wait_until="domcontentloaded", timeout=30_000)
        box = _box(page, _XIANYU_BOX)
        if box is None and "SUCCESS" in seen["ret"]:
            return {"logged_in": True, "waited_s": 0}
        _shoot(page, box, out)

        def box_gone_reload():  # the box closes after the scan; load once more for a fresh answer
            if box is not None and not seen["reloaded"] and not box.is_visible():
                seen["reloaded"] = True
                page.reload(wait_until="domcontentloaded", timeout=30_000)

        return _until(page, wait_s, lambda: "SUCCESS" in seen["ret"], box_gone_reload)

    return cdp_call(flow, timeout=wait_s + 90, cdp_url=DEFAULT_CDP_URL)


# The walled sources whose login this can bring back; infra_jobs reads it to word its logout push.
SOURCES = {"xiaohongshu": xiaohongshu, "zhihu": zhihu, "xianyu": xianyu}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m omniseek.core.login_qr",
                                 description="Save a walled source's login QR as a PNG and wait for the scan.")
    ap.add_argument("source", choices=sorted(SOURCES))
    ap.add_argument("--out", required=True, help="where to write the PNG of the login box")
    ap.add_argument("--wait", type=int, default=240, help="seconds the tab stays open for the scan")
    a = ap.parse_args(argv)
    res = SOURCES[a.source](a.out, a.wait)
    _say(res)
    return 0 if res.get("logged_in") else 1


if __name__ == "__main__":
    sys.exit(main())
