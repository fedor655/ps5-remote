"""Fake home agent for local tests — no PS5 needed.

Connects to a relay exactly like agent/agent.py and streams a synthetic feed in the same binary frames:
H.264 Main profile (Annex-B, SPS/PPS before every IDR, no periodic keyframes — like the PS5) and Opus 48 kHz
stereo in 10 ms packets (silence; --beep for a 400 Hz tone). A keyframe request from the relay is answered after --key-delay seconds (the PS5 takes
about 1 s), so recovery after loss behaves like the real thing.

Every frame carries its send time (wall clock, ms) as a barcode in the top-left corner: 40 blocks of 24×24 px,
32 bits of time + an 8-bit checksum. tests/webrtc_test.py reads it from the picture the browser shows to measure
end-to-end latency and freezes.

    python tests/fake_agent.py [--relay ws://127.0.0.1:8770/ws/agent] [--fps 60] [--kbps 8000] [--key-delay 1.0]

Needs PyAV with libx264 / libopus (the PyAV wheels have both). Token: agent_token from server/config.json
(or the PS5_AGENT_TOKEN environment variable).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import struct
import sys
import time
from array import array
from fractions import Fraction
from pathlib import Path

import aiohttp
import av
from av.video.frame import PictureType

ROOT = Path(__file__).resolve().parent.parent
W, H = 1280, 720
BLOCK, BITS = 24, 40


def split_nals(buf: bytes) -> list[bytes]:
    out, i, n = [], 0, len(buf)
    starts = []
    while True:
        j = buf.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        starts.append(j + 3)
        i = j + 3
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        nal = buf[s:e].rstrip(b"\x00") if k + 1 < len(starts) else buf[s:e]
        if nal:
            out.append(nal)
    return out


class Picture:
    """Y plane with a noisy area (keeps the bitrate realistic), a moving bar and the time barcode."""

    def __init__(self):
        self.y = bytearray(b"\x50" * (W * H))
        self.uv = bytes([128]) * (W // 2 * H // 2)
        self.n = 0

    def frame(self, stamp_ms: int) -> av.VideoFrame:
        y = self.y
        y[:] = b"\x50" * (W * H)
        noise = os.urandom(480 * 270)  # incompressible: x264 has to spend the bitrate on it
        for r in range(270):
            o = (300 + r) * W + 600
            y[o:o + 480] = noise[r * 480:(r + 1) * 480]
        x = (self.n * 9) % (W - 60)
        bar = b"\xd0" * 60
        for r in range(100, H):
            y[r * W + x:r * W + x + 60] = bar
        bits = stamp_ms & 0xFFFFFFFF
        chk = sum(bits.to_bytes(4, "big")) & 0xFF
        word = bits | (chk << 32)
        for i in range(BITS):
            v = b"\xeb" * BLOCK if (word >> i) & 1 else b"\x10" * BLOCK
            for r in range(BLOCK):
                o = r * W + i * BLOCK
                y[o:o + BLOCK] = v
        self.n += 1
        f = av.VideoFrame(W, H, "yuv420p")
        f.planes[0].update(bytes(y))
        f.planes[1].update(self.uv)
        f.planes[2].update(self.uv)
        return f


class FakeAgent:
    def __init__(self, args):
        self.args = args
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.t0 = time.monotonic()
        self.key_at = 0.0       # when to force the next IDR (0 = not requested)
        self.key_asked = 0.0
        self.sps = self.pps = None
        self.sent = {"video": 0, "keys": 0, "bytes": 0}

    def ts(self) -> int:
        return int((time.monotonic() - self.t0) * 1000) & 0xFFFFFFFF

    def make_encoder(self):
        a = self.args
        enc = av.CodecContext.create("libx264", "w")
        enc.width, enc.height, enc.pix_fmt = W, H, "yuv420p"
        enc.time_base = Fraction(1, a.fps)
        enc.framerate = a.fps
        enc.bit_rate = a.kbps * 1000
        enc.options = {"preset": "superfast", "tune": "zerolatency", "profile": "main", "forced-idr": "1",
                       "x264-params": f"keyint=infinite:min-keyint=1:scenecut=0:repeat-headers=1:bframes=0:"
                                      f"vbv-maxrate={a.kbps}:vbv-bufsize={a.kbps // 6}"}
        enc.open()
        return enc

    async def send(self, data: bytes):
        if self.ws is not None and not self.ws.closed:
            try:
                await self.ws.send_bytes(data)
            except Exception:  # noqa: BLE001
                pass

    async def video_loop(self):
        enc, pic = self.make_encoder(), Picture()
        period = 1 / self.args.fps
        nxt = time.monotonic()
        pts = 0
        first = True
        while True:
            nxt += period
            delay = nxt - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                nxt = time.monotonic()
            f = pic.frame(int(time.time() * 1000))
            f.pts = pts
            pts += 1
            now = time.monotonic()
            if first or (self.key_at and now >= self.key_at):
                f.pict_type = PictureType.I
                self.key_at = 0.0
                first = False
            for pkt in enc.encode(f):
                await self.send_video(bytes(pkt))

    async def send_video(self, buf: bytes):
        body, key = [], False
        for nal in split_nals(buf):
            t = nal[0] & 0x1F
            if t == 7:
                self.sps = nal
            elif t == 8:
                self.pps = nal
            elif t in (6, 9):
                continue
            else:
                key = key or t == 5
                body.append(nal)
        if not body:
            return
        if key and self.sps and self.pps:
            body = [self.sps, self.pps] + body
            self.sent["keys"] += 1
            if self.key_asked:
                print(f"keyframe sent {int((time.monotonic() - self.key_asked) * 1000)} ms after the request", flush=True)
                self.key_asked = 0.0
        annexb = b"".join(b"\x00\x00\x00\x01" + n for n in body)
        self.sent["video"] += 1
        self.sent["bytes"] += len(annexb)
        await self.send(bytes([1, 1 if key else 0]) + struct.pack("!I", self.ts()) + annexb)

    async def audio_loop(self):
        enc = av.CodecContext.create("libopus", "w")
        enc.sample_rate, enc.layout, enc.format, enc.bit_rate = 48000, "stereo", "s16", 96000
        enc.options = {"frame_duration": "10", "application": "lowdelay"}
        enc.open()
        tone = array("h")
        amp = 3000 if self.args.beep else 0  # silent by default: an open tab would play it through the speakers
        for i in range(480):  # 400 Hz: exactly 4 periods in 10 ms
            v = int(amp * math.sin(2 * math.pi * 400 * i / 48000))
            tone.extend((v, v))
        pcm = tone.tobytes()
        nxt = time.monotonic()
        pts = 0
        while True:
            nxt += 0.01
            delay = nxt - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                nxt = time.monotonic()
            fr = av.AudioFrame(format="s16", layout="stereo", samples=480)
            fr.planes[0].update(pcm)
            fr.sample_rate = 48000
            fr.pts = pts
            pts += 480
            for pkt in enc.encode(fr):
                await self.send(bytes([2, 0]) + struct.pack("!I", self.ts()) + bytes(pkt))

    async def status_loop(self):
        while True:
            if self.ws is not None and not self.ws.closed:
                await self.ws.send_str(json.dumps({"type": "status", "state": "streaming", "detail": "",
                                                   "preset": "high", "width": W, "height": H}))
            await asyncio.sleep(10)

    async def run(self):
        token = os.environ.get("PS5_AGENT_TOKEN") or json.loads(
            (ROOT / "server" / "config.json").read_text(encoding="utf-8"))["agent_token"]
        asyncio.ensure_future(self.video_loop())
        asyncio.ensure_future(self.audio_loop())
        asyncio.ensure_future(self.status_loop())
        while True:
            try:
                async with aiohttp.ClientSession() as s:
                    async with s.ws_connect(self.args.relay, headers={"Authorization": f"Bearer {token}"},
                                            heartbeat=15, max_msg_size=0) as ws:
                        self.ws = ws
                        print("connected to", self.args.relay, flush=True)
                        await ws.send_str(json.dumps({"type": "status", "state": "streaming", "detail": "",
                                                      "preset": "high", "width": W, "height": H}))
                        async for msg in ws:
                            if msg.type != aiohttp.WSMsgType.TEXT:
                                continue
                            m = json.loads(msg.data)
                            if m.get("type") == "keyframe" and not self.key_at:
                                self.key_asked = time.monotonic()
                                self.key_at = self.key_asked + self.args.key_delay
                                print(f"keyframe requested ({m.get('why')})", flush=True)
            except Exception as e:  # noqa: BLE001
                print("relay link:", e, flush=True)
            self.ws = None
            await asyncio.sleep(2)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--relay", default="ws://127.0.0.1:8770/ws/agent")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--kbps", type=int, default=8000)
    ap.add_argument("--key-delay", type=float, default=1.0, help="seconds until a requested IDR (PS5 ≈ 1 s)")
    ap.add_argument("--beep", action="store_true", help="audible 400 Hz tone instead of silence")
    args = ap.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(FakeAgent(args).run())


if __name__ == "__main__":
    main()
