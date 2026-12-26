"""WebRTC vs WebSocket video path — end-to-end check in a real browser, optionally on a bad network.

Run a relay (with aiortc installed) and tests/fake_agent.py first, then:

    python tests/webrtc_test.py ПАРОЛЬ_ОТ_САЙТА.txt [--base http://127.0.0.1:8770/] [--via both|rtc|ws]
        [--secs 40] [--browser chrome|edge|firefox] [--netem "loss 2% delay 40ms 10ms"]

For every path it opens the site in a headless browser (Chrome/Edge over the DevTools protocol, Firefox over
WebDriver BiDi — no extra Python packages), picks the path in the page settings and measures from the barcode
the fake agent puts into every frame:
  latency  — from the frame leaving the agent to the browser showing it: p50 / p95 / max, ms
  freezes  — gaps between shown frames over 250 ms: count, longest, total
  fps      — frames shown per second
It fails if the WebRTC page did not actually use WebRTC (window.__media().via) or showed no picture.

--netem applies `tc qdisc replace dev loopback0 root netem <args>` inside WSL for the measurement (and removes it
after). That only shapes traffic when the relay runs in WSL with mirrored networking and the browser on Windows
connects to 127.0.0.1 (see AGENTS.md → «Тест WebRTC»): then everything the relay sends to the browser — TCP and
UDP alike — gets the same loss / delay, which is the fair comparison. Against the real server (--base https://…)
there is no barcode: only freezes and fps are measured.

Local relay on Windows: start it with PS5_RTC_IPS=127.0.0.1 (Chrome/Edge get --allow-loopback-in-peer-connection).
Firefox offers only its default-route interface as an ICE candidate (no loopback); on a PC with a VPN that is
the tunnel address — add it: PS5_RTC_IPS=127.0.0.1,<that address>. Against the real server none of this matters.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import aiohttp

MEASURE_JS = r"""
(() => {
  const m = window.__m = { lat: [], gaps: [], ft: [], last: 0, frames: 0, bad: 0, t0: performance.now() };
  const cv = document.createElement('canvas'); cv.width = 960; cv.height = 24;
  const cx = cv.getContext('2d', { willReadFrequently: true });
  window.__frameHook = (src) => {
    const now = Date.now(), t = performance.now();
    if (m.last) m.gaps.push(t - m.last);
    m.last = t; m.frames++;
    try {
      cx.drawImage(src, 0, 0, 960, 24, 0, 0, 960, 24);
      const d = cx.getImageData(0, 0, 960, 12 + 1).data;
      let lo = 0, hi = 0;
      for (let i = 0; i < 40; i++) {
        const x = i * 24 + 12, y = 12, on = d[(y * 960 + x) * 4] > 128 ? 1 : 0;
        if (i < 32) lo = (lo | (on << i)) >>> 0; else hi |= on << (i - 32);
      }
      const chk = ((lo >>> 24) + ((lo >>> 16) & 255) + ((lo >>> 8) & 255) + (lo & 255)) & 255;
      if (chk !== hi) { m.bad++; return; }
      // <video> (WebRTC): called when the frame is presented. Canvas (WebSocket): called at decode time — take the
      // time at the next animation frame instead, so both paths are measured at the moment the frame is shown.
      const push = (t2, tp) => { const lat = ((t2 % 4294967296) - lo + 4294967296) % 4294967296; if (lat < 60000) { m.lat.push(lat); m.ft.push([tp, lat]); } else m.bad++; };
      if (src.tagName === 'CANVAS') requestAnimationFrame(() => push(Date.now(), performance.now())); else push(now, t);
    } catch (e) { m.bad++; }
  };
  return true;
})()
"""

SUMMARY_JS = r"""
(async () => {
  const m = window.__m, pct = (a, p) => { if (!a.length) return null; const s = a.slice().sort((x, y) => x - y); return Math.round(s[Math.min(s.length - 1, Math.floor(p / 100 * s.length))]); };
  const secs = (performance.now() - m.t0) / 1000;
  const fr = m.gaps.filter((g) => g > 250);
  return { secs: +secs.toFixed(1), frames: m.frames, fps: +(m.frames / secs).toFixed(1),
    lat_p50: pct(m.lat, 50), lat_p95: pct(m.lat, 95), lat_max: m.lat.length ? Math.round(Math.max(...m.lat)) : null,
    freezes: fr.length, freeze_max: fr.length ? Math.round(Math.max(...fr)) : 0, freeze_total: Math.round(fr.reduce((a, b) => a + b, 0)),
    unreadable: m.bad, media: window.__media ? window.__media() : null, rtp: await rtpStats(),
    // after the network came back: first frame shown that is fresh again (latency under 300 ms)
    recovery_ms: window.__restored ? (() => { const f = m.ft.find(([t, l]) => t > window.__restored && l < 300); return f ? Math.round(f[0] - window.__restored) : -1; })() : null };
  async function rtpStats() { // browser's own view of the WebRTC video stream
    if (typeof pc === 'undefined' || !pc) return null;
    let v = null;
    (await pc.getStats()).forEach((s) => { if (s.type === 'inbound-rtp' && s.kind === 'video') v = s; });
    if (!v) return null;
    const jb = v.jitterBufferEmittedCount ? Math.round(1000 * v.jitterBufferDelay / v.jitterBufferEmittedCount) : null;
    return { recv: v.framesReceived, decoded: v.framesDecoded, dropped: v.framesDropped, fps: v.framesPerSecond,
      lost: v.packetsLost, nack: v.nackCount, pli: v.pliCount, freezes: v.freezeCount, freeze_s: v.totalFreezesDuration,
      jitter_buffer_ms: jb, decoder: v.decoderImplementation };
  }
})()
"""

BROWSERS = {
    "chrome": [r"C:\Program Files\Google\Chrome\Application\chrome.exe", "/usr/bin/google-chrome"],
    "edge": [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"],
    "firefox": [r"C:\Program Files\Mozilla Firefox\firefox.exe", "/usr/bin/firefox"],
}


def find_browser(kind: str) -> str:
    for p in BROWSERS[kind]:
        if Path(p).exists():
            return p
    exe = shutil.which(kind)
    if exe:
        return exe
    sys.exit(f"{kind} not found")


class Page:
    """Just enough of CDP (Chromium) / WebDriver BiDi (Firefox) to navigate and evaluate JavaScript."""

    def __init__(self, kind: str, port: int):
        self.kind, self.port = kind, port
        self.http = aiohttp.ClientSession()
        self.ws = None
        self.n = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.context = None

    async def connect(self):
        for _ in range(60):
            try:
                if self.kind == "firefox":
                    self.ws = await self.http.ws_connect(f"ws://127.0.0.1:{self.port}/session", max_msg_size=0)
                else:
                    async with self.http.get(f"http://127.0.0.1:{self.port}/json/list") as r:
                        targets = [t for t in await r.json() if t.get("type") == "page"]
                    self.ws = await self.http.ws_connect(targets[0]["webSocketDebuggerUrl"], max_msg_size=0)
                break
            except Exception:  # noqa: BLE001
                await asyncio.sleep(0.5)
        else:
            raise RuntimeError("browser did not open its debugging port")
        asyncio.ensure_future(self._read())
        if self.kind == "firefox":
            await self.call("session.new", capabilities={})
            tree = await self.call("browsingContext.getTree")
            self.context = tree["contexts"][0]["context"]

    async def _read(self):
        async for msg in self.ws:
            d = json.loads(msg.data)
            fut = self.pending.pop(d.get("id"), None)
            if fut and not fut.done():
                fut.set_result(d)

    async def call(self, method: str, **params):
        self.n += 1
        fut = asyncio.get_running_loop().create_future()
        self.pending[self.n] = fut
        await self.ws.send_str(json.dumps({"id": self.n, "method": method, "params": params}))
        d = await asyncio.wait_for(fut, 60)
        if "error" in d:
            raise RuntimeError(f"{method}: {d['error']} {d.get('message', '')}")
        return d.get("result", {})

    async def goto(self, url: str):
        if self.kind == "firefox":
            await self.call("browsingContext.navigate", context=self.context, url=url, wait="complete")
        else:
            await self.call("Page.navigate", url=url)
            for _ in range(100):
                await asyncio.sleep(0.2)
                try:
                    if await self.eval("document.readyState") == "complete":
                        break
                except Exception:  # noqa: BLE001
                    pass
        await asyncio.sleep(0.5)

    async def eval(self, expr: str):
        if self.kind == "firefox":
            r = await self.call("script.evaluate", expression=expr, awaitPromise=True,
                                target={"context": self.context}, resultOwnership="none",
                                serializationOptions={"maxObjectDepth": 6})
            if r.get("type") == "exception":
                raise RuntimeError(r.get("exceptionDetails"))
            return _bidi_value(r.get("result", {}))
        r = await self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            raise RuntimeError(r["exceptionDetails"].get("exception", {}).get("description") or r["exceptionDetails"])
        return r.get("result", {}).get("value")

    async def close(self):
        if self.ws is not None:
            await self.ws.close()
        await self.http.close()


def _bidi_value(v):
    t = v.get("type")
    if t in ("undefined", "null"):
        return None
    if t == "array":
        return [_bidi_value(x) for x in v.get("value", [])]
    if t == "object":
        return {k: _bidi_value(x) for k, x in v.get("value", [])}
    return v.get("value")


def launch(kind: str, port: int, profile: str) -> subprocess.Popen:
    exe = find_browser(kind)
    if kind == "firefox":
        Path(profile, "user.js").write_text("\n".join(f'user_pref("{k}", {json.dumps(v)});' for k, v in {
            "media.autoplay.default": 0, "media.autoplay.blocking_policy": 0,
            "media.peerconnection.ice.loopback": True, "media.peerconnection.ice.obfuscate_host_addresses": False,
            "remote.prefs.recommended": True, "browser.shell.checkDefaultBrowser": False,
        }.items()), encoding="utf-8")
        args = [exe, "-headless", "-no-remote", "-profile", profile, f"--remote-debugging-port={port}", "about:blank"]
    else:
        args = [exe, "--headless=new", f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--autoplay-policy=no-user-gesture-required",
                "--allow-loopback-in-peer-connection", "--window-size=1280,800", "about:blank"]
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def netem(args: str | None, dev: str):
    if os.environ.get("PS5_NETEM_DRY"):
        print("   (netem dry run)", args)
        return
    base = ["wsl", "-d", os.environ.get("PS5_WSL_DISTRO", "Ubuntu"), "-u", "root", "--", "tc", "qdisc"]
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    if args:
        subprocess.run(base + ["replace", "dev", dev, "root", "netem", *args.split()], check=True, env=env)
    else:
        subprocess.run(base + ["del", "dev", dev, "root"], check=False, env=env, stderr=subprocess.DEVNULL)


async def run_path(page: Page, base: str, pw: str, via: str, secs: int, warm: int, netem_args: str | None, dev: str,
                   blackout: float = 0, first_timeout: int = 30):
    pref = "auto" if via == "rtc" else "ws"
    await page.goto(base)
    st = await page.eval(f"""(async () => {{ const r = await fetch('login', {{ method: 'POST',
        body: new URLSearchParams({{ name: 'Тест {via.upper()}', password: {json.dumps(pw)} }}) }}); return r.status; }})()""")
    if st != 200:
        raise RuntimeError(f"login failed: HTTP {st}")
    await page.eval(f"""localStorage.setItem('helpSeen', 'true'); localStorage.setItem('sound', 'false');
        localStorage.setItem('mediaVia', {json.dumps(json.dumps(pref))}); true""")
    await page.goto(base)
    await page.eval(MEASURE_JS)
    t0 = time.monotonic()
    first = None
    while time.monotonic() - t0 < first_timeout:
        await asyncio.sleep(0.25)
        s = await page.eval("window.__m.frames")
        if s:
            first = time.monotonic() - t0
            break
    media = await page.eval("window.__media()")
    if first is None:
        return {"via": via, "error": f"no picture in {first_timeout} s", "media": media}
    await asyncio.sleep(warm)
    if netem_args or blackout:
        netem(netem_args or "delay 0ms", dev)
    try:
        await page.eval(MEASURE_JS)  # reset counters: measure the steady state only
        if blackout:  # in the middle: the link goes dead for a moment (tunnel switch, lift, handover)
            await asyncio.sleep(secs / 2)
            netem(_with_loss(netem_args or "delay 0ms", "100%"), dev)
            await asyncio.sleep(blackout)
            netem(netem_args or "delay 0ms", dev)
            await page.eval("window.__restored = performance.now(); true")
            await asyncio.sleep(secs / 2)
        else:
            await asyncio.sleep(secs)
        res = await page.eval(SUMMARY_JS)
    finally:
        if netem_args or blackout:
            netem(None, dev)
    res["via"], res["first_frame_s"] = via, round(first, 1)
    return res


def _with_loss(args: str, loss: str) -> str:
    """Same netem arguments with the loss replaced (e.g. by 100% for a blackout)."""
    out, skip = [], 0
    parts = args.split()
    for i, a in enumerate(parts):
        if skip:
            skip -= 1
            continue
        if a == "loss":
            j = i + 1
            if j < len(parts) and parts[j] in ("random", "state", "gemodel"):
                j += 1
            k = j
            while k < len(parts) and parts[k].endswith("%"):
                k += 1
            skip = k - i - 1
            continue
        out.append(a)
    return " ".join(out + ["loss", loss])


def show(r: dict):
    if "error" in r:
        print(f"  {r['via']:>3}: FAIL — {r['error']} (media: {r.get('media')})")
        return
    md = r.get("media") or {}
    rtc = md.get("rtc") or {}
    extra = f" · loss {rtc.get('loss')}% · resent {rtc.get('nacks')} · PLI {rtc.get('pli')}" if rtc else ""
    print(f"  {r['via']:>3}: path={md.get('via')} first frame {r['first_frame_s']} s · {r['fps']} fps · "
          f"latency p50 {r['lat_p50']} / p95 {r['lat_p95']} / max {r['lat_max']} ms · "
          f"freezes>250ms {r['freezes']} (longest {r['freeze_max']} ms, total {r['freeze_total']} ms){extra}"
          + (f" · recovery after blackout {r['recovery_ms']} ms" if r.get("recovery_ms") is not None else ""))


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pwfile")
    ap.add_argument("--base", default="http://127.0.0.1:8770/")
    ap.add_argument("--via", default="both", choices=["both", "rtc", "ws"])
    ap.add_argument("--secs", type=int, default=40)
    ap.add_argument("--warm", type=int, default=3)
    ap.add_argument("--browser", default="chrome", choices=list(BROWSERS))
    ap.add_argument("--netem", default=None, help='e.g. "loss 2% delay 40ms 10ms" (relay in WSL, see docstring)')
    ap.add_argument("--netem-dev", default="loopback0")
    ap.add_argument("--blackout", type=float, default=0, help="seconds of 100%% loss in the middle (needs WSL relay)")
    ap.add_argument("--first-timeout", type=int, default=30, help="wait this long for the first frame (real PS5: 60)")
    ap.add_argument("--port", type=int, default=9333)
    args = ap.parse_args()
    pw = open(args.pwfile, encoding="utf-8").read().splitlines()[1].strip()
    base = args.base.rstrip("/") + "/"
    print(f"{args.browser} → {base}" + (f" · netem: {args.netem}" if args.netem else ""))
    results, ok = [], True
    for via in (["rtc", "ws"] if args.via == "both" else [args.via]):
        profile = tempfile.mkdtemp(prefix="ps5test-")
        proc = launch(args.browser, args.port, profile)
        page = Page(args.browser, args.port)
        try:
            await page.connect()
            r = await run_path(page, base, pw, via, args.secs, args.warm, args.netem, args.netem_dev, args.blackout,
                               args.first_timeout)
        except Exception as e:  # noqa: BLE001
            r = {"via": via, "error": str(e)}
        finally:
            await page.close()
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
            shutil.rmtree(profile, ignore_errors=True)
        show(r)
        results.append(r)
        if "error" in r or (via == "rtc" and (r.get("media") or {}).get("via") != "rtc"):
            ok = False
    print("ИТОГ:", "всё прошло" if ok else "ЕСТЬ ОШИБКИ")
    print(json.dumps(results, ensure_ascii=False))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
