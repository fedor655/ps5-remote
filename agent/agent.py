"""PS5 Remote — home agent.

Runs on a PC in the same LAN as the PS5. Keeps an outbound WebSocket to the relay
server, opens a Remote Play session when somebody is watching, forwards the raw
H.264 video + Opus audio (no re-encoding) and applies controller input.

    python agent.py            # uses config.json next to this file
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import struct
import sys
import time
from pathlib import Path

import aiohttp
import av
from pyremoteplay import takion_pb2
from pyremoteplay.controller import Controller
from pyremoteplay.receiver import AVReceiver
from pyremoteplay.session import Session

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
CONSOLE = json.loads((HERE / "console.json").read_text(encoding="utf-8"))
if os.environ.get("PS5_RELAY"):  # e.g. ws://127.0.0.1:8770/ws/agent for local testing
    CFG["relay"] = os.environ["PS5_RELAY"]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(HERE / "agent.log", encoding="utf-8")],
)
for noisy in ("pyremoteplay.protobuf", "pyremoteplay.stream", "pyremoteplay.av"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("agent")

PROFILE = {"hosts": {CONSOLE["host_id"]: {"type": CONSOLE["host_type"], "data": {
    "RegistKey": bytes.fromhex(CONSOLE["regist_key_raw"]).rstrip(b"\0").hex(),
    "RP-Key": CONSOLE["rp_key"],
}}}}

MSG_VIDEO, MSG_AUDIO, MSG_SNAPSHOT = 1, 2, 3
MIN_HOLD = 0.06  # seconds a button stays down even if released sooner
# quality presets: (resolution, fps, bitrate preset) — bitrate: VERY_LOW 2, LOW 4, MEDIUM 6, HIGH 10 Mbit/s
PRESETS = {
    "high": ("720p", "high", "high"),
    "medium": ("720p", "high", "low"),
    "low": ("540p", "high", "very_low"),
    "min": ("360p", "low", "very_low"),
}
PRESET_RU = {"high": "Высокое", "medium": "Среднее", "low": "Низкое", "min": "Минимум"}
RES_WH = {"720p": (1280, 720), "540p": (960, 540), "360p": (640, 360), "1080p": (1920, 1080)}
BUTTONS = {str(getattr(b, "name", b)).upper() for b in Controller.buttons()}

# Recording (video files of every stream, written on this PC; the relay can switch it off)
REC_DIR = Path(os.path.expandvars(CFG.get("recordings_dir", str(Path.home() / "Videos" / "PS5 Remote"))))
REC_MAX_GB = float(CFG.get("recordings_max_gb", 8))        # delete oldest recordings above this total
REC_MIN_FREE_GB = float(CFG.get("recordings_min_free_gb", 5))  # never fill the disk below this
REC_ROTATE_MIN = float(CFG.get("recordings_rotate_min", 30))  # start a new file every N minutes


class Recorder:
    """Muxes the raw H.264 + Opus packets into .mkv files (no re-encoding) with a .txt timeline next to each.

    Called from pyremoteplay's AV thread (video/audio) and from the asyncio loop (notes/stop) — hence the lock.
    """

    def __init__(self, agent: "Agent"):
        import threading  # noqa: PLC0415
        self.agent = agent
        self.lock = threading.Lock()
        self.enabled = bool(CFG.get("record", True))
        self.out = None
        self.txt = None
        self.path: Path | None = None
        self.t0 = 0
        self.wall0 = 0.0
        self.last_v = self.last_a = -1
        self.vs = self.aus = None
        self.failed = False
        self.recent_notes: list[str] = []

    # ---- public
    def set_enabled(self, on: bool):
        self.enabled = on
        if not on:
            self.stop("запись выключена")
        log.info("recording %s", "enabled" if on else "disabled")

    def video(self, annexb: bytes, key: bool, ts: int, size: tuple[int, int]):
        if not self.enabled or self.failed:
            return
        with self.lock:
            try:
                if self.out is None:
                    if not key:
                        return
                    self._open(ts, size)
                    if self.out is None:
                        return
                elif key and (ts - self.t0) > REC_ROTATE_MIN * 60_000:
                    self._close("новый файл каждые %d мин" % REC_ROTATE_MIN)
                    self._open(ts, size)
                    if self.out is None:
                        return
                pts = max(ts - self.t0, self.last_v + 1)
                self.last_v = pts
                p = av.Packet(annexb)
                p.stream, p.pts, p.dts, p.time_base, p.is_keyframe = self.vs, pts, pts, self.vs.time_base, key
                self.out.mux(p)
            except Exception as e:  # noqa: BLE001 — never let recording break the stream
                log.warning("recording video failed: %s", e)
                self._fail()

    def audio(self, buf: bytes, ts: int):
        if self.out is None:
            return
        with self.lock:
            if self.out is None:
                return
            try:
                pts = max(ts - self.t0, self.last_a + 1)
                self.last_a = pts
                p = av.Packet(buf)
                p.stream, p.pts, p.dts, p.time_base = self.aus, pts, pts, self.aus.time_base
                self.out.mux(p)
            except Exception as e:  # noqa: BLE001
                log.warning("recording audio failed: %s", e)
                self._fail()

    def note(self, text: str):
        stamp = time.strftime("%H:%M:%S")
        self.recent_notes = (self.recent_notes + [f"{stamp} {text}"])[-8:]
        with self.lock:
            if self.txt:
                self._write_note(text)

    def stop(self, why: str = "трансляция закончилась"):
        with self.lock:
            self._close(why)
        self.failed = False  # next session may try again

    def status(self) -> dict:
        return {"recording": self.out is not None, "recording_file": self.path.name if self.path and self.out else "",
                "recordings_dir": str(REC_DIR), "recordings_gb": round(self._total_bytes() / 1e9, 2)}

    # ---- internals (lock held)
    def _write_note(self, text: str):
        off = int(time.time() - self.wall0)
        self.txt.write(f"[{off // 3600:02d}:{off % 3600 // 60:02d}:{off % 60:02d}] {time.strftime('%H:%M:%S')}  {text}\n")
        self.txt.flush()

    def _open(self, ts: int, size: tuple[int, int]):
        import fractions  # noqa: PLC0415
        REC_DIR.mkdir(parents=True, exist_ok=True)
        self._enforce_quota()
        if self._free_gb() < REC_MIN_FREE_GB:
            log.warning("recording skipped: only %.1f GB free", self._free_gb())
            return
        name = time.strftime("%Y-%m-%d_%H-%M-%S")
        self.path = REC_DIR / f"{name}.mkv"
        out = av.open(str(self.path), "w", format="matroska")
        vs = out.add_stream("h264")
        vs.width, vs.height = size
        vs.time_base = fractions.Fraction(1, 1000)
        aus = out.add_stream("opus", rate=48000)
        aus.layout = "stereo"
        aus.time_base = fractions.Fraction(1, 1000)
        self.out, self.vs, self.aus = out, vs, aus
        self.t0, self.wall0, self.last_v, self.last_a = ts, time.time(), -1, -1
        self.txt = open(REC_DIR / f"{name}.txt", "w", encoding="utf-8")
        self.txt.write(f"Запись PS5 Remote: {self.path.name}\nНачало: {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                       "Слева — время от начала видео, потом время суток и событие.\n")
        if self.recent_notes:
            self.txt.write("Недавние события до начала записи:\n" + "".join(f"    {n}\n" for n in self.recent_notes))
        self.txt.write("\n")
        self._write_note("запись началась")
        log.info("recording to %s", self.path)
        self.agent.push_status_threadsafe()

    def _close(self, why: str):
        if self.out is None:
            return
        try:
            self._write_note(f"запись остановлена ({why})")
            self.txt.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.out.close()
        except Exception as e:  # noqa: BLE001
            log.warning("closing recording failed: %s", e)
        log.info("recording saved: %s (%.1f MB)", self.path, self.path.stat().st_size / 1e6 if self.path.exists() else 0)
        self.out = self.txt = None
        self.agent.push_status_threadsafe()
        self._enforce_quota()

    def _fail(self):
        self.failed = True
        try:
            self._close("ошибка записи")
        except Exception:  # noqa: BLE001
            self.out = None

    def _files(self) -> list[Path]:
        if not REC_DIR.exists():
            return []
        return sorted(REC_DIR.glob("*.mkv"), key=lambda p: p.stat().st_mtime)

    def _total_bytes(self) -> int:
        return sum(p.stat().st_size for p in self._files())

    @staticmethod
    def _free_gb() -> float:
        import shutil  # noqa: PLC0415
        return shutil.disk_usage(REC_DIR if REC_DIR.exists() else Path.home()).free / 1e9

    def _enforce_quota(self):
        files = [p for p in self._files() if p != self.path or self.out is None]
        total = sum(p.stat().st_size for p in self._files())
        while files and (total > REC_MAX_GB * 1e9 or self._free_gb() < REC_MIN_FREE_GB):
            old = files.pop(0)
            size = old.stat().st_size
            try:
                old.unlink()
                old.with_suffix(".txt").unlink(missing_ok=True)
                total -= size
                log.info("recording quota: deleted %s", old.name)
            except Exception as e:  # noqa: BLE001
                log.warning("cannot delete %s: %s", old, e)
                break


def split_nals(buf: bytes) -> list[bytes]:
    """Split an Annex-B buffer into NAL units (without start codes, zero padding stripped)."""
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
        nal = buf[s:e].rstrip(b"\x00")
        if nal:
            out.append(nal)
    return out


class Bridge(AVReceiver):
    """Receives assembled frames from pyremoteplay (worker thread) and hands them to the agent."""

    def __init__(self, agent: "Agent"):
        super().__init__()
        self.agent = agent
        self.sps = self.pps = None
        self.t0 = time.monotonic()
        self.frames = 0
        self.decoder = av.codec.CodecContext.create("h264", "r")
        self.last_frame = None  # latest decoded av.VideoFrame (for snapshots)
        self.width = self.height = 0
        self.size = RES_WH.get(PRESETS[agent.preset][0], (1280, 720))  # until the first frame is decoded

    # pyremoteplay hooks — we do not want its decoders
    def _get_video_codec(self):
        self._video_decoder = None

    def _get_audio_codec(self, header: bytes):
        self._audio_config = {"channels": header[0], "rate": struct.unpack_from("!I", header, 2)[0]}
        log.info("audio config %s", self._audio_config)

    def handle_video(self, frame):  # unused
        pass

    def handle_audio(self, frame):  # unused
        pass

    def ts(self) -> int:
        return int((time.monotonic() - self.t0) * 1000) & 0xFFFFFFFF

    def handle_video_data(self, buf: bytes):
        nals = split_nals(buf)
        body, key = [], False
        for nal in nals:
            t = nal[0] & 0x1F
            if t == 7:
                self.sps = nal
            elif t == 8:
                self.pps = nal
            elif t in (9, 6):  # AUD / SEI — drop
                continue
            else:
                if t == 5:
                    key = True
                body.append(nal)
        if not body:
            return
        if key and self.sps and self.pps:
            body = [self.sps, self.pps] + body
        annexb = b"".join(b"\x00\x00\x00\x01" + n for n in body)
        self.frames += 1
        ts = self.ts()
        self.agent.from_thread(bytes([MSG_VIDEO, 1 if key else 0]) + struct.pack("!I", ts) + annexb, key)
        self.agent.recorder.video(annexb, key, ts, (self.width, self.height) if self.width else self.size)
        # keep a decoded copy for snapshots
        try:
            for f in self.decoder.decode(av.packet.Packet(annexb)):
                self.last_frame = f
                self.width, self.height = f.width, f.height
        except Exception:  # noqa: BLE001 — a broken P-frame just waits for the next keyframe
            pass

    def handle_audio_data(self, buf: bytes):
        ts = self.ts()
        self.agent.from_thread(bytes([MSG_AUDIO, 0]) + struct.pack("!I", ts) + buf, None)
        self.agent.recorder.audio(buf, ts)

    def snapshot_jpeg(self, quality: int = 80) -> bytes | None:
        f = self.last_frame
        if f is None:
            return None
        img = f.to_image()
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue()


class Agent:
    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.session: Session | None = None
        self.bridge: Bridge | None = None
        self.controller: Controller | None = None
        self.want_stream = False
        self.state = "idle"
        self.detail = ""
        self.out: asyncio.Queue = asyncio.Queue(maxsize=600)
        self.wait_key = False
        self.last_key_req = 0.0
        self.key_pending = 0.0
        self.pressed_at: dict[str, float] = {}
        self.lost_since: float | None = None
        self.preset = CFG.get("preset", "high") if CFG.get("preset", "high") in PRESETS else "high"
        self.restarting = False
        # when we last closed a working session (PS5 needs a few s to free it); "now" at start-up,
        # because a previous run of this agent may still be holding the console
        self.released_at = time.monotonic()
        self.switch_reason = ""
        self.session_task: asyncio.Task | None = None
        self.recorder = Recorder(self)

    # ---------- plumbing ----------
    def push_status_threadsafe(self):
        """Re-send the current status (e.g. recording started/stopped) — callable from any thread."""
        if self.loop is not None:
            self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self.set_state(self.state, self.detail, quiet=True)))
    def from_thread(self, data: bytes, key: bool | None):
        self.loop.call_soon_threadsafe(self._enqueue, data, key)

    def _enqueue(self, data: bytes, key: bool | None):
        if key is not None:  # video
            if key and self.key_pending:
                log.info("keyframe arrived %.0f ms after request", (time.monotonic() - self.key_pending) * 1000)
                self.key_pending = 0.0
            if self.wait_key and not key:
                return
            if key:
                self.wait_key = False
        if self.out.full():
            # network can't keep up: flush video and restart from a keyframe
            dropped = 0
            keep = []
            while not self.out.empty():
                item = self.out.get_nowait()
                if item[0] != MSG_VIDEO:
                    keep.append(item)
                else:
                    dropped += 1
            for item in keep[-50:]:
                self.out.put_nowait(item)
            self.wait_key = True
            self.request_keyframe("backlog")
            log.warning("send backlog: dropped %d video frames", dropped)
            if key is not None and not key:
                return
        self.out.put_nowait(data)

    async def send_json(self, obj: dict):
        if self.ws is not None and not self.ws.closed:
            try:
                await self.ws.send_str(json.dumps(obj))
            except Exception:  # noqa: BLE001
                pass

    async def set_state(self, state: str, detail: str = "", quiet: bool = False):
        self.state, self.detail = state, detail
        if not quiet:
            log.info("state=%s %s", state, detail)
        extra = {"preset": self.preset, **self.recorder.status()}
        if self.bridge and self.bridge.width:
            extra.update(width=self.bridge.width, height=self.bridge.height)
        await self.send_json({"type": "status", "state": state, "detail": detail, **extra})

    # ---------- PS5 session ----------
    def request_keyframe(self, why: str = ""):
        now = time.monotonic()
        if now - self.last_key_req < 0.5:
            return
        self.last_key_req = now
        s = self.session
        try:
            stream = s.stream if s else None
            if stream is None:
                return
            # Takion IDRREQUEST (same message chiaki-ng uses); channel 1, flag 1
            msg = takion_pb2.TakionMessage()
            msg.type = takion_pb2.TakionMessage.PayloadType.IDRREQUEST
            stream.send_data(msg.SerializeToString(), 1, 1, True)
            self.key_pending = time.monotonic()
            log.info("keyframe requested (%s)", why)
        except Exception as e:  # noqa: BLE001
            log.warning("keyframe request failed: %s", e)

    async def run_session(self):
        attempt = 0
        while self.want_stream:
            attempt += 1
            self.bridge = Bridge(self)
            res, fps, quality = PRESETS[self.preset]
            self.session = Session(
                CFG.get("ps5_host", "192.168.1.50"), PROFILE, receiver=self.bridge,
                resolution=res, fps=fps, quality=quality, codec="h264",
            )
            self.controller = Controller()
            self.controller.connect(self.session)
            await self.set_state("connecting", f"attempt {attempt}")
            try:
                # pyremoteplay waits for the PS5's "ready" message without a timeout — it once hung for hours
                ok = await asyncio.wait_for(self.session.start(wakeup=True), 30)
            except asyncio.TimeoutError:
                ok = False
                self.session.error = "PS5 did not finish the session handshake (timeout)"
                log.warning("session.start timed out")
            except Exception as e:  # noqa: BLE001
                ok = False
                self.session.error = str(e)
            if not ok:
                err = self.session.error or "unknown error"
                waking = "Standby" in err
                busy = "Another Remote Play session" in err
                if waking:
                    await self.set_state("waking", "консоль в режиме покоя — будим")
                elif busy and time.monotonic() - self.released_at < 30:
                    # our own previous session: the PS5 takes ~5–15 s to let it go
                    await self.set_state("switching", self.switch_reason or "переподключаемся к консоли")
                elif busy:
                    await self.set_state("busy", "к PS5 подключено другое устройство через Remote Play — ждём, пока оно отключится")
                else:
                    await self.set_state("error", err)
                self._teardown()
                await asyncio.sleep(10 if waking else 2 if busy else 5)
                continue
            ready = await self.session.async_wait(20)
            if not ready:
                await self.set_state("error", "stream did not start")
                self._teardown()
                await asyncio.sleep(3)
                continue
            self.controller.start()
            self.wait_key = False
            self.switch_reason = ""
            await self.set_state("streaming")
            attempt = 0
            # watch the session
            while self.want_stream and self.session and not self.session.is_stopped:
                await asyncio.sleep(0.5)
            reason = (self.session.error or self.session.disconnect_reason) if self.session else ""
            self._teardown()
            if self.restarting:
                self.restarting = False
                self.switch_reason = f"переключаем качество на «{PRESET_RU.get(self.preset, self.preset)}»"
                await self.set_state("switching", self.switch_reason)
                await asyncio.sleep(1)
            elif self.want_stream:
                log.info("session ended: %s", reason)
                if "shutting down" in (reason or "").lower():
                    detail = "PS5 закрыла подключение (другое устройство подключилось через Remote Play или консоль засыпает) — переподключаемся"
                else:
                    detail = f"связь с консолью прервалась ({reason or 'без причины'}) — переподключаемся"
                self.switch_reason = detail
                await self.set_state("switching", detail)
                await asyncio.sleep(3)
        await self.set_state("idle")

    def _teardown(self):
        if self.session is not None and self.session.is_ready:
            self.released_at = time.monotonic()
        self.recorder.stop("трансляция закончилась")
        try:
            if self.controller:
                self.controller.disconnect()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.session:
                self.session.stop()
        except Exception:  # noqa: BLE001
            pass
        self.controller = None
        self.session = None

    def start_stream(self):
        self.want_stream = True
        if self.session_task is None or self.session_task.done():
            self.session_task = asyncio.create_task(self.run_session())

    def stop_stream(self):
        self.want_stream = False
        self._teardown()

    async def set_preset(self, preset: str):
        if preset not in PRESETS or preset == self.preset:
            await self.set_state(self.state, self.detail)
            return
        log.info("quality %s -> %s", self.preset, preset)
        self.preset = preset
        if self.session is not None and self.state == "streaming":
            self.restarting = True
            self._teardown()  # run_session notices and reconnects with the new preset
        else:
            await self.set_state(self.state, self.detail)

    # ---------- input ----------
    def apply_input(self, m: dict):
        c = self.controller
        if c is None or self.session is None or not self.session.is_ready:
            return
        t = m.get("type")
        try:
            if t == "btn":
                name = str(m.get("name", "")).upper()
                if name not in BUTTONS:
                    return
                action = m.get("action", "tap")
                if action == "tap":
                    c.button(name, "press")
                    self.pressed_at[name] = time.monotonic()
                    self.loop.call_later(float(m.get("hold", 0.12)), self._release, name)
                elif action == "press":
                    c.button(name, "press")
                    self.pressed_at[name] = time.monotonic()
                else:  # release — keep every press visible to the console for at least MIN_HOLD
                    held = time.monotonic() - self.pressed_at.get(name, 0)
                    if held < MIN_HOLD:
                        self.loop.call_later(MIN_HOLD - held, self._release, name)
                    else:
                        self._release(name)
            elif t == "stick":
                x = max(-1.0, min(1.0, float(m.get("x", 0))))
                y = max(-1.0, min(1.0, float(m.get("y", 0))))
                c.stick(m.get("stick", "left"), point=(x, y))
        except Exception as e:  # noqa: BLE001
            log.warning("input %s failed: %s", m, e)

    def _release(self, name: str):
        self.pressed_at.pop(name, None)
        if self.controller is not None and self.session is not None and self.session.is_ready:
            try:
                self.controller.button(name, "release")
            except Exception:  # noqa: BLE001
                pass

    async def wake(self):
        from pyremoteplay.ddp import wakeup
        from pyremoteplay.util import format_regist_key
        key = format_regist_key(PROFILE["hosts"][CONSOLE["host_id"]]["data"]["RegistKey"])
        wakeup(CFG.get("ps5_host", "192.168.1.50"), key, host_type=CONSOLE["host_type"])
        await self.set_state(self.state, "wake signal sent")

    async def standby(self):
        if self.session and self.session.is_ready:
            ok = await self.session.async_standby()
            await self.set_state(self.state, "standby ok" if ok else "standby failed")

    # ---------- relay connection ----------
    async def sender(self):
        while True:
            data = await self.out.get()
            ws = self.ws
            if ws is None or ws.closed:
                continue
            try:
                await ws.send_bytes(data)
            except Exception:  # noqa: BLE001
                pass

    async def handle(self, m: dict):
        t = m.get("type")
        if t == "start":
            self.start_stream()
        elif t == "stop":
            self.stop_stream()
        elif t == "keyframe":
            self.wait_key = True
            self.request_keyframe(m.get("why", "viewer"))
        elif t in ("btn", "stick"):
            self.apply_input(m)
        elif t == "snapshot":
            jpg = self.bridge.snapshot_jpeg(int(m.get("quality", 80))) if self.bridge else None
            rid = int(m.get("id", 0))
            payload = jpg or b""
            await self.ws.send_bytes(bytes([MSG_SNAPSHOT, 0]) + struct.pack("!I", rid) + payload)
        elif t == "quality":
            await self.set_preset(str(m.get("preset", "")))
        elif t == "note":
            self.recorder.note(str(m.get("text", ""))[:300])
        elif t == "record":
            await asyncio.get_running_loop().run_in_executor(None, self.recorder.set_enabled, bool(m.get("on")))
            await self.set_state(self.state, self.detail, quiet=True)
        elif t == "wake":
            await self.wake()
        elif t == "standby":
            await self.standby()
        elif t == "ping":
            await self.send_json({"type": "pong", "t": m.get("t")})

    async def main(self):
        self.loop = asyncio.get_running_loop()
        asyncio.create_task(self.sender())
        url = CFG["relay"]
        headers = {"Authorization": f"Bearer {CFG['token']}"}
        backoff = 1
        while True:
            try:
                async with aiohttp.ClientSession() as http:
                    async with http.ws_connect(url, headers=headers, heartbeat=15, max_msg_size=0) as ws:
                        self.ws = ws
                        self.lost_since = None
                        backoff = 1
                        log.info("connected to relay %s", url)
                        await self.set_state(self.state, self.detail)
                        async for msg in ws:
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                await self.handle(json.loads(msg.data))
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
            except Exception as e:  # noqa: BLE001
                log.warning("relay connection: %s", e)
            self.ws = None
            if self.lost_since is None:
                self.lost_since = time.monotonic()
            elif self.want_stream and time.monotonic() - self.lost_since > 60:
                log.info("relay gone for >60 s — closing the PS5 stream")
                self.stop_stream()
            log.info("relay disconnected, retry in %ss", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)


if __name__ == "__main__":
    if sys.platform == "win32":
        # The default Proactor loop is not safe when pyremoteplay's controller/AV threads write to the
        # UDP socket concurrently ("Fatal write error on datagram transport" → session dropped).
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(Agent().main())
    except KeyboardInterrupt:
        pass
