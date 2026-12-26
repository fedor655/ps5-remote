"""PS5 Remote — relay server.

Sits on a public server. The home agent connects in with a bearer token; browsers log in
with a name + password and get the video/audio over WebRTC (RTP/UDP, see rtc.py) or, as a
fallback, relayed over the WebSocket; input goes back over the WebSocket — but only from
whoever is allowed to play. An admin (separate password) sees who
is connected / waiting, hands out control, kicks/bans, changes the entry mode and reads the
event log. There is also a small HTTP API (for scripts / Claude): snapshot, input, power.

Config: config.json next to this file (see config.example.json).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import struct
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from aiohttp import WSMsgType, web

import rtc

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
STATIC = HERE / "static"
SESSIONS_FILE = HERE / "sessions.json"
SETTINGS_FILE = HERE / "settings.json"
USERS_FILE = HERE / "users.json"
GEO_DIR = HERE / "geo"
EVENTS_FILE = HERE / "events.jsonl"
EVENTS_MAX_BYTES = 2_000_000
COOKIE = "ps5r"
COOKIE_TTL = 30 * 24 * 3600
STOP_GRACE = float(CFG.get("stop_grace_sec", 90))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("relay")
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

MSG_VIDEO, MSG_AUDIO, MSG_SNAPSHOT = 1, 2, 3
VIEWER_IDLE_SEC = 30 * 60  # a page with no interaction at all for this long is disconnected
NOTE_EVENTS = {"join", "leave", "control", "played", "revoked", "kick", "ban", "afk", "quality", "wants_to_play", "idle_kick"}
EV_NOTE = {"join": "зашёл:", "leave": "ушёл:", "control": "управление:", "played": "сыграл:", "revoked": "доступ отозван:",
           "kick": "выкинут:", "ban": "забанен:", "afk": "бездействие:", "quality": "качество:", "wants_to_play": "в очередь:",
           "idle_kick": "отключён за бездействие:"}
# Latency control. Thresholds are relative to the viewer's own baseline (the smallest send→ack delay seen
# recently ≈ RTT + ack interval), so a VPN / mobile path with 150–300 ms of normal delay isn't punished.
MAX_EXTRA_LAG_MS = 900     # stop sending delta frames when lag exceeds baseline by this much
RESUME_EXTRA_LAG_MS = 250  # resume (with a fresh keyframe) once back within baseline + this
MIN_MAX_LAG_MS = 1000      # never trip below this absolute lag


# ---------------------------------------------------------------- small helpers
def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ts_diff(a: int, b: int) -> int:
    """a - b for 32-bit wrapping millisecond timestamps."""
    return ((a - b + 0x80000000) & 0xFFFFFFFF) - 0x80000000


def pw_ok(pw: str, salt_key: str, hash_key: str) -> bool:
    if hash_key not in CFG:
        return False
    salt = base64.b64decode(CFG[salt_key])
    want = base64.b64decode(CFG[hash_key])
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000), want)


def short_device(ua: str) -> str:
    ua = ua or ""
    os_ = ("iPhone" if "iPhone" in ua else "iPad" if "iPad" in ua else "Android" if "Android" in ua
           else "Windows" if "Windows" in ua else "Mac" if "Mac OS" in ua else "Linux" if "Linux" in ua else "?")
    br = ("Яндекс" if "YaBrowser" in ua else "Edge" if "Edg/" in ua else "Opera" if "OPR/" in ua
          else "Firefox" if "Firefox" in ua else "Chrome" if "Chrome" in ua else "Safari" if "Safari" in ua
          else "Python" if "Python" in ua else "?")
    return f"{os_} · {br}"


def client_ip(request: web.Request) -> str:
    return request.headers.get("X-Real-IP") or request.remote or "?"


# ---------------------------------------------------------------- geo (offline DB-IP lite databases, CC BY 4.0)
_GEO_READERS: dict = {}
_GEO_CACHE: dict[str, str] = {}


def _geo_reader(kind: str):
    if kind not in _GEO_READERS:
        try:
            import maxminddb  # noqa: PLC0415
            path = GEO_DIR / f"dbip-{kind}-lite.mmdb"
            _GEO_READERS[kind] = maxminddb.open_database(str(path)) if path.exists() else None
        except Exception as e:  # noqa: BLE001
            log.warning("geo db %s unavailable: %s", kind, e)
            _GEO_READERS[kind] = None
    return _GEO_READERS[kind]


def geo(ip: str) -> str:
    """'Россия · MTS PJSC' — country and network operator of an IP, from local databases only."""
    if not ip or ip in _GEO_CACHE:
        return _GEO_CACHE.get(ip, "")
    parts = []
    if ip.startswith(("10.", "192.168.", "127.", "172.16.", "::1")):
        parts.append("локальная сеть / VPN")
    else:
        try:
            c = _geo_reader("country")
            rec = c.get(ip) if c else None
            names = (rec or {}).get("country", {}).get("names", {})
            if names:
                parts.append(names.get("ru") or names.get("en"))
            a = _geo_reader("asn")
            rec = a.get(ip) if a else None
            if rec and rec.get("autonomous_system_organization"):
                parts.append(rec["autonomous_system_organization"])
        except Exception:  # noqa: BLE001
            pass
    _GEO_CACHE[ip] = " · ".join(p for p in parts if p)
    return _GEO_CACHE[ip]


BTN_RU = {"cross": "✕", "circle": "◯", "square": "□", "triangle": "△", "up": "↑", "down": "↓", "left": "←", "right": "→"}


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600} ч {sec % 3600 // 60} мин" if sec >= 3600 else f"{sec // 60} мин {sec % 60} с" if sec >= 60 else f"{sec} с"


# ---------------------------------------------------------------- persistent state
class Store:
    """Sessions, settings, bans, the event log and per-person history."""

    def __init__(self):
        self.sessions: dict[str, dict] = self._load(SESSIONS_FILE, {})
        self.settings: dict = {"entry": "open", "control": "granted", "queue": "auto", "idle_min": 5,
                               "autoplay": True, "record": True, **self._load(SETTINGS_FILE, {})}
        self.users: dict[str, dict] = self._load(USERS_FILE, {})
        self.bans: dict[str, float] = {}  # ip -> until
        self.events: deque[dict] = deque(maxlen=400)
        if EVENTS_FILE.exists():
            try:
                for line in EVENTS_FILE.read_text(encoding="utf-8").splitlines()[-400:]:
                    self.events.append(json.loads(line))
            except Exception:  # noqa: BLE001
                pass
        now = time.time()
        self.sessions = {k: v for k, v in self.sessions.items() if v.get("expires", 0) > now}

    @staticmethod
    def _load(path: Path, default):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return default

    def save_sessions(self):
        SESSIONS_FILE.write_text(json.dumps(self.sessions, ensure_ascii=False), encoding="utf-8")

    def save_settings(self):
        SETTINGS_FILE.write_text(json.dumps(self.settings, ensure_ascii=False), encoding="utf-8")

    def session_by_id(self, sid: str) -> dict | None:
        return next((s for s in self.sessions.values() if s.get("id") == sid), None)

    def user_touch(self, name: str, ip: str = "", ua: str = "", **inc):
        """Update the long-term history of a person (by name): last seen, IPs with country/ISP, devices, counters."""
        if not name or name == "API":
            return
        now = now_iso()
        u = self.users.setdefault(name.strip().lower(), {
            "name": name, "first": now, "last": now, "logins": 0, "visits": 0, "play_sec": 0, "plays": 0,
            "presses": 0, "buttons": {}, "ips": {}, "devices": []})
        u["name"], u["last"] = name, now
        if ip:
            rec = u["ips"].setdefault(ip, {"first": now})
            rec["last"] = now
            rec["geo"] = rec.get("geo") or geo(ip)
        if ua:
            d = short_device(ua)
            if d not in u["devices"]:
                u["devices"].append(d)
        for k, v in inc.items():
            if k == "buttons":
                for b, n in v.items():
                    u["buttons"][b] = u["buttons"].get(b, 0) + n
            else:
                u[k] = u.get(k, 0) + v
        try:
            USERS_FILE.write_text(json.dumps(self.users, ensure_ascii=False), encoding="utf-8")
        except Exception as err:  # noqa: BLE001
            log.warning("users write failed: %s", err)

    def event(self, ev: str, name: str = "", ip: str = "", detail: str = "") -> dict:
        e = {"t": now_iso(), "ev": ev, "name": name, "ip": ip, "detail": detail}
        if ip and ev in ("login", "login_failed", "join", "waiting"):
            g = geo(ip)
            if g:
                e["geo"] = g
        self.events.append(e)
        if ev in NOTE_EVENTS:  # timeline for the video recording on the home PC
            asyncio.ensure_future(HUB.to_agent({"type": "note", "text": " ".join(
                x for x in (EV_NOTE.get(ev, ev), name, detail) if x)}))
        log.info("event %s %s %s %s", ev, name, ip, detail)
        try:
            if EVENTS_FILE.exists() and EVENTS_FILE.stat().st_size > EVENTS_MAX_BYTES:
                EVENTS_FILE.replace(EVENTS_FILE.with_suffix(".jsonl.1"))
            with EVENTS_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        except Exception as err:  # noqa: BLE001
            log.warning("event log write failed: %s", err)
        asyncio.ensure_future(HUB.push_admin({"type": "log", "event": e}))
        return e

    def banned(self, ip: str) -> bool:
        until = self.bans.get(ip, 0)
        if until and until < time.time():
            self.bans.pop(ip, None)
            return False
        return bool(until)


STORE: Store  # created in make_app()


def session_of(request: web.Request) -> dict | None:
    """Cookie session, or the API token (acts as admin 'API')."""
    tok = request.cookies.get(COOKIE)
    s = STORE.sessions.get(tok) if tok else None
    if s and s.get("expires", 0) > time.time():
        return s
    h = request.headers.get("Authorization", "")
    bearer = h[7:] if h.startswith("Bearer ") else request.query.get("token", "")
    if bearer and hmac.compare_digest(bearer, CFG["api_token"]):
        return {"id": "api", "name": "API", "role": "admin", "approved": True, "ip": client_ip(request), "ua": "api"}
    return None


# ---------------------------------------------------------------- viewers
class Viewer:
    """One browser tab. Keeps its own queue and bounds latency using the browser's acks."""

    def __init__(self, ws: web.WebSocketResponse, sess: dict, ip: str, ua: str):
        self.ws = ws
        self.sess = sess
        self.ip = ip
        self.ua = ua
        self.since = time.time()
        self.q: asyncio.Queue = asyncio.Queue(maxsize=240)
        self.wait_key = True
        self.congested = False
        self.inflight: deque[tuple[int, float]] = deque()  # (video ts, wall time handed to the socket), not yet acked
        self.delay_samples: deque[tuple[float, int]] = deque()  # (when, send→ack delay ms) for the baseline
        self.congestion_events = 0
        self.acks_seen = False  # pages that don't ack (old cached version) skip latency control
        self.pressed: set[str] = set()
        self.sticks_active: set[str] = set()
        self.task: asyncio.Task | None = None
        self.ws_media = True  # video/audio over this WebSocket; False while the page gets them over WebRTC
        self.ws_media_off = 0.0  # when the socket copy was switched off (safety net in rtc_stats_loop)
        self.rtc: rtc.RtcPeer | None = None
        self.last_congestion = 0.0

    def via(self) -> str:
        return "webrtc" if self.rtc and self.rtc.state == "connected" and not self.ws_media else "ws"

    @property
    def sid(self) -> str:
        return self.sess["id"]

    @property
    def name(self) -> str:
        return self.sess.get("name", "?")

    def approved(self) -> bool:
        return self.sess.get("role") == "admin" or bool(self.sess.get("approved"))

    def can_control(self) -> bool:
        if not self.approved():
            return False
        if self.sess.get("role") == "admin":
            return True
        return STORE.settings.get("control") == "all" or self.sid in HUB.players

    def lag(self) -> int:
        if not self.inflight or not self.acks_seen:
            return 0
        return int((time.monotonic() - self.inflight[0][1]) * 1000)

    def baseline(self) -> int:
        now = time.monotonic()
        while self.delay_samples and now - self.delay_samples[0][0] > 15:
            self.delay_samples.popleft()
        return min((d for _, d in self.delay_samples), default=150)

    def max_lag(self) -> int:
        return max(MIN_MAX_LAG_MS, self.baseline() + MAX_EXTRA_LAG_MS)

    def on_ack(self, ts: int):
        self.acks_seen = True
        ts &= 0xFFFFFFFF
        now = time.monotonic()
        last_sent_at = None
        while self.inflight and ts_diff(self.inflight[0][0], ts) <= 0:
            last_sent_at = self.inflight.popleft()[1]
        if last_sent_at is not None:  # how long the newest acked frame took to be confirmed
            self.delay_samples.append((now, int((now - last_sent_at) * 1000)))
        if self.congested and self.lag() <= self.baseline() + RESUME_EXTRA_LAG_MS and self.q.qsize() < 10:
            self.congested = False
            self.wait_key = True
            HUB.ask_keyframe("viewer caught up", force=True)

    def _enter_congestion(self, why: str):
        if not self.congested:
            self.congested = True
            self.congestion_events += 1
            log.info("viewer %s/%s congested (%s, lag %d ms, queue %d)", self.name, self.ip, why, self.lag(), self.q.qsize())
            asyncio.ensure_future(self.send_json({"type": "congestion", "count": self.congestion_events}))
        keep = []
        while not self.q.empty():
            d = self.q.get_nowait()
            if d[0] != MSG_VIDEO:
                keep.append(d)
        for d in keep[-50:]:
            self.q.put_nowait(d)

    def push(self, data: bytes, kind: int, key: bool):
        if kind == MSG_VIDEO:
            lag, limit = self.lag(), self.max_lag()
            if lag > limit or self.q.qsize() > 45:
                self._enter_congestion(f"lag>{limit}" if lag > limit else "queue")
            if self.congested:
                return
            if self.wait_key and not key:
                HUB.ask_keyframe("viewer waiting")
                return
            if key:
                self.wait_key = False
        if self.q.full():
            self._enter_congestion("queue full")
            if kind == MSG_VIDEO:
                return
        self.q.put_nowait(data)

    async def pump(self):
        while True:
            data = await self.q.get()
            try:
                await self.ws.send_bytes(data)
            except Exception:  # noqa: BLE001
                return
            if data[0] == MSG_VIDEO:
                self.inflight.append((struct.unpack_from("!I", data, 2)[0], time.monotonic()))
                if len(self.inflight) > 2000:
                    self.inflight.clear()

    async def send_json(self, obj: dict):
        try:
            await self.ws.send_str(json.dumps(obj, ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass

    def you(self) -> dict:
        queue = HUB.queue()
        return {"type": "you", "id": self.sid, "name": self.name, "role": self.sess.get("role"),
                "approved": self.approved(), "can_control": self.can_control(),
                "requested": self.sid in HUB.requests,
                "queue_pos": queue.index(self.sid) + 1 if self.sid in queue else 0, "queue_len": len(queue),
                "player": HUB.name_of(next(iter(HUB.players))) if HUB.players else "",
                "control_mode": STORE.settings.get("control"), "entry_mode": STORE.settings.get("entry"),
                "idle_min": STORE.settings.get("idle_min", 0), "revoked": bool(self.sess.get("no_control")),
                "recording": bool(HUB.status.get("recording"))}


# ---------------------------------------------------------------- hub
class Hub:
    def __init__(self):
        self.agent: web.WebSocketResponse | None = None
        self.viewers: set[Viewer] = set()
        self.players: set[str] = set()    # session ids allowed to control (besides admins)
        self.requests: dict[str, float] = {}  # session id -> requested at (the play queue)
        self.last_input: dict[str, float] = {}     # session id -> last button/stick from them
        self.last_activity: dict[str, float] = {}  # session id -> last interaction with the page
        self.play: dict[str, dict] = {}  # session id -> current control period {start, name, ip, buttons, sticks}
        self.status: dict = {"state": "offline", "detail": "home agent not connected"}
        self.lease_until = 0.0
        self.stop_task: asyncio.Task | None = None
        self.snap_waiters: dict[int, asyncio.Future] = {}
        self.snap_id = 0
        self.last_key_ask = 0.0
        self.last_key_seen = 0.0  # when the last keyframe came from the agent
        self.stats = {"video_bytes": 0, "frames": 0, "since": time.time()}
        self.bps = 0.0            # stream bitrate over the last few seconds (WebRTC pacing)
        self.rtc_on = False
        self.clock = rtc.Clock()  # RTP timestamps for WebRTC viewers

    # --- agent link
    async def to_agent(self, obj: dict) -> bool:
        if self.agent is None or self.agent.closed:
            return False
        try:
            await self.agent.send_str(json.dumps(obj))
            return True
        except Exception:  # noqa: BLE001
            return False

    def ask_keyframe(self, why: str, force: bool = False):
        now = time.time()
        if now - self.last_key_ask < 1.0 and not force:
            return
        self.last_key_ask = now
        asyncio.ensure_future(self.to_agent({"type": "keyframe", "why": why}))

    def ask_keyframe_rtc(self, why: str):
        """PLI / FIR from browsers: they repeat it until the keyframe arrives (~1 s from the PS5) — ask once."""
        if self.last_key_ask > self.last_key_seen and time.time() - self.last_key_ask < 1.5:
            return
        self.ask_keyframe(why)

    def watching(self) -> list[Viewer]:
        return [v for v in self.viewers if v.approved()]

    def wanted(self) -> bool:
        return bool(self.watching()) or time.time() < self.lease_until

    async def reconcile(self):
        if self.wanted():
            if self.stop_task:
                self.stop_task.cancel()
                self.stop_task = None
            await self.to_agent({"type": "start"})
        elif self.stop_task is None:
            self.stop_task = asyncio.ensure_future(self._stop_later())

    async def _stop_later(self):
        try:
            while True:
                await asyncio.sleep(max(STOP_GRACE, self.lease_until - time.time()))
                if not self.wanted():
                    log.info("nobody watching — stopping stream")
                    await self.to_agent({"type": "stop"})
                    return
        except asyncio.CancelledError:
            pass
        finally:
            self.stop_task = None

    def lease(self, seconds: float):
        self.lease_until = max(self.lease_until, time.time() + seconds)

    # --- status / admin fan-out
    def public_status(self) -> dict:
        el = max(1.0, time.time() - self.stats["since"])
        return {**self.status, "agent": self.agent is not None and not self.agent.closed,
                "viewers": len(self.watching()), "webrtc": self.rtc_on,
                "kbps": round(self.stats["video_bytes"] * 8 / 1000 / el), "fps": round(self.stats["frames"] / el, 1)}

    async def broadcast_status(self):
        msg = {"type": "status", **self.public_status()}
        for v in list(self.viewers):
            await v.send_json(msg)

    def sync_play(self):
        """Open/close 'control periods' so we can log how long each person played and what they pressed."""
        now = time.time()
        controlling = {}
        for v in self.viewers:
            if v.can_control() and v.sess.get("id") != "api":
                controlling.setdefault(v.sid, v)
        for sid, v in controlling.items():
            if sid not in self.play:
                self.play[sid] = {"start": now, "name": v.name, "ip": v.ip, "buttons": {}, "sticks": 0}
        for sid in [s for s in self.play if s not in controlling]:
            p = self.play.pop(sid)
            dur = now - p["start"]
            presses = sum(p["buttons"].values())
            if dur < 5 and not presses and not p["sticks"]:
                continue
            top = sorted(p["buttons"].items(), key=lambda kv: -kv[1])[:8]
            btns = ", ".join(f"{BTN_RU.get(b, b.upper())} {n}" for b, n in top)
            STORE.event("played", p["name"], p["ip"], f"{fmt_dur(dur)} · {presses} нажатий"
                        + (f" ({btns})" if btns else "") + (f" · стики {p['sticks']}" if p["sticks"] else ""))
            STORE.user_touch(p["name"], play_sec=int(dur), plays=1, presses=presses, buttons=p["buttons"])

    def count_input(self, v: Viewer, m: dict):
        p = self.play.get(v.sid)
        if not p:
            return
        if m.get("type") == "btn" and m.get("action") in ("press", "tap"):
            b = str(m.get("name"))
            p["buttons"][b] = p["buttons"].get(b, 0) + 1
        elif m.get("type") == "stick" and (m.get("x") or m.get("y")):
            p["sticks"] += 1

    async def refresh(self):
        """Something about people changed: tell everyone their role, and admins the full picture."""
        self.sync_play()
        for v in list(self.viewers):
            await v.send_json(v.you())
        await self.broadcast_status()
        await self.push_admin(self.admin_state())

    async def push_admin(self, obj: dict):
        for v in list(self.viewers):
            if v.sess.get("role") == "admin":
                await v.send_json(obj)

    def admin_state(self) -> dict:
        people: dict[str, dict] = {}
        for v in self.viewers:
            queue = self.queue()
            p = people.setdefault(v.sid, {
                "id": v.sid, "name": v.name, "role": v.sess.get("role"), "ip": v.ip, "device": short_device(v.ua),
                "since": int(v.since), "approved": v.approved(), "playing": v.can_control(),
                "player": v.sid in self.players, "requested": v.sid in self.requests,
                "queue_pos": queue.index(v.sid) + 1 if v.sid in queue else 0,
                "idle": int(time.time() - max(self.last_input.get(v.sid, 0), self.last_activity.get(v.sid, 0), v.since)),
                "revoked": bool(v.sess.get("no_control")), "geo": geo(v.ip),
                "presses": sum(self.play.get(v.sid, {}).get("buttons", {}).values()),
                "tabs": 0, "lag": 0, "via": v.via(), "rtc": None})
            p["tabs"] += 1
            p["lag"] = max(p["lag"], v.lag())
            if v.via() == "webrtc":
                p["via"], p["rtc"] = "webrtc", v.rtc.info()
            p["since"] = min(p["since"], int(v.since))
        return {"type": "admin_state", "people": sorted(people.values(), key=lambda p: p["since"]),
                "settings": STORE.settings, "log": list(STORE.events)[-150:], "now": int(time.time()),
                "bans": {ip: int(u) for ip, u in STORE.bans.items() if u > time.time()},
                "users": sorted(STORE.users.values(), key=lambda u: u.get("last", ""), reverse=True)[:100],
                "recording": {"on": bool(self.status.get("recording")), "file": self.status.get("recording_file", ""),
                              "dir": self.status.get("recordings_dir", ""), "used_gb": self.status.get("recordings_gb")}}

    # --- media
    def on_media(self, data: bytes):
        kind = data[0]
        if kind == MSG_SNAPSHOT:
            rid = struct.unpack_from("!I", data, 2)[0]
            fut = self.snap_waiters.pop(rid, None)
            if fut and not fut.done():
                fut.set_result(data[6:])
            return
        key = kind == MSG_VIDEO and data[1] & 1 == 1
        if kind == MSG_VIDEO:
            self.stats["video_bytes"] += len(data)
            self.stats["frames"] += 1
            if key:
                self.last_key_seen = time.time()
            el = time.time() - self.stats["since"]
            if el > 5:
                self.bps = self.stats["video_bytes"] * 8 / el
                self.stats = {"video_bytes": 0, "frames": 0, "since": time.time()}
        peers = []
        for v in list(self.viewers):
            if v.approved():
                if v.ws_media:
                    v.push(data, kind, key)
                if v.rtc is not None and v.rtc.video.open:
                    peers.append(v.rtc)
        if kind not in (MSG_VIDEO, MSG_AUDIO):
            return
        # the clocks run even without WebRTC viewers, so a new one just continues the timeline
        if kind == MSG_VIDEO:
            pts = self.clock.video(struct.unpack_from("!I", data, 2)[0])
            if peers:
                pkt = rtc.make_packet(data[6:], pts, rtc.VIDEO_TB)
                for p in peers:
                    p.push_video(pkt, key)
        else:
            pts = self.clock.audio(data[6:])
            if peers:
                pkt = rtc.make_packet(data[6:], pts, rtc.AUDIO_TB)
                for p in peers:
                    p.push_audio(pkt)

    async def snapshot(self, quality: int = 80, timeout: float = 25) -> bytes | None:
        self.lease(300)
        await self.reconcile()
        deadline = time.time() + timeout
        while time.time() < deadline and self.status.get("state") != "streaming":
            await asyncio.sleep(0.3)
        while True:
            self.snap_id = (self.snap_id + 1) & 0xFFFFFFFF
            rid = self.snap_id
            fut = asyncio.get_running_loop().create_future()
            self.snap_waiters[rid] = fut
            if not await self.to_agent({"type": "snapshot", "id": rid, "quality": quality}):
                self.snap_waiters.pop(rid, None)
                return None
            try:
                data = await asyncio.wait_for(fut, 10)
            except asyncio.TimeoutError:
                self.snap_waiters.pop(rid, None)
                data = b""
            if data or time.time() > deadline:
                return data or None
            await asyncio.sleep(0.5)

    # --- control
    async def release_inputs(self, v: Viewer):
        """Lift every button/stick this viewer was holding (when control is taken away)."""
        for b in list(v.pressed):
            await self.to_agent({"type": "btn", "name": b, "action": "release"})
        for st in list(v.sticks_active):
            await self.to_agent({"type": "stick", "stick": st, "x": 0, "y": 0})
        v.pressed.clear()
        v.sticks_active.clear()

    def queue(self) -> list[str]:
        """Play queue: online, approved people who asked to play (and weren't cut off by the admin), oldest first."""
        online = {v.sid: v for v in self.viewers if v.approved()}
        return [sid for sid, _ in sorted(self.requests.items(), key=lambda kv: kv[1])
                if sid in online and not online[sid].sess.get("no_control")]

    async def on_arrival(self, v: Viewer):
        """'autoplay': whoever comes in gets control right away (or joins the queue if someone is playing)."""
        if (not STORE.settings.get("autoplay") or STORE.settings.get("control") == "all" or not v.approved()
                or v.sess.get("role") == "admin" or v.sess.get("no_control") or v.sid in self.players):
            return
        if v.sid not in self.requests:
            self.requests[v.sid] = time.time()
        await self.advance("вход на сайт", force=True)
        if v.sid not in self.players:  # someone else is playing: they're in the queue now — tell everyone
            q = self.queue()
            STORE.event("wants_to_play", v.name, v.ip, f"автоматически при входе, в очереди {q.index(v.sid) + 1 if v.sid in q else '?'}-й")
            await self.refresh()

    async def advance(self, why: str, force: bool = False):
        """Queue mode 'auto' (or force): if nobody is playing, hand control to the first in line."""
        if (STORE.settings.get("queue") != "auto" and not force) or STORE.settings.get("control") == "all":
            return
        online = {v.sid for v in self.viewers if v.approved()}
        if self.players and self.players & online:
            return
        q = self.queue()
        if q:
            await self.set_player(q[0], f"очередь ({why})")
        elif self.players:
            self.players = set()
            await self.refresh()

    async def watchdog(self):
        """AFK rules: idle player loses control; a completely idle page gets disconnected."""
        while True:
            await asyncio.sleep(10)
            try:
                now = time.time()
                idle_min = float(STORE.settings.get("idle_min", 0) or 0)
                for sid in list(self.players):
                    if idle_min and now - self.last_input.get(sid, now) > idle_min * 60:
                        name = self.name_of(sid)
                        for v in list(self.viewers):
                            if v.sid == sid:
                                await v.send_json({"type": "afk", "what": "control", "min": idle_min})
                        STORE.event("afk", name, "", f"нет нажатий {idle_min:g} мин — управление снято")
                        self.players.discard(sid)
                        for v in list(self.viewers):
                            if v.sid == sid:
                                await self.release_inputs(v)
                        await self.refresh()
                        await self.advance("бездействие игрока")
                for v in list(self.viewers):
                    if v.sess.get("role") == "admin":
                        continue
                    last = max(self.last_activity.get(v.sid, v.since), self.last_input.get(v.sid, 0), v.since)
                    if now - last > VIEWER_IDLE_SEC:
                        STORE.event("idle_kick", v.name, v.ip, f"неактивен {VIEWER_IDLE_SEC // 60} мин")
                        await v.send_json({"type": "afk", "what": "site", "min": VIEWER_IDLE_SEC // 60})
                        await v.ws.close()
            except Exception as e:  # noqa: BLE001
                log.warning("watchdog: %s", e)

    async def set_player(self, sid: str | None, by: str):
        """Give control to one person (exclusive). None = nobody but admins."""
        old = set(self.players)
        self.players = {sid} if sid else set()
        if sid:
            self.requests.pop(sid, None)
            self.last_input[sid] = time.time()
            s = STORE.session_by_id(sid)
            if s and s.pop("no_control", None):  # an explicit grant lifts an earlier revoke
                STORE.save_sessions()
        for v in list(self.viewers):
            if v.sid in old and v.sid not in self.players:
                await self.release_inputs(v)
        name = self.name_of(sid) if sid else ""
        STORE.event("control", name, "", f"управление выдал {by}" if sid else f"управление забрал {by}")
        await self.refresh()

    def name_of(self, sid: str) -> str:
        for v in self.viewers:
            if v.sid == sid:
                return v.name
        s = next((s for s in STORE.sessions.values() if s["id"] == sid), None)
        return s["name"] if s else sid

    async def kick(self, sid: str, by: str, ban: bool = False):
        ip = ""
        for tok, s in list(STORE.sessions.items()):
            if s["id"] == sid:
                ip = s.get("ip", "")
                del STORE.sessions[tok]
        STORE.save_sessions()
        self.players.discard(sid)
        self.requests.pop(sid, None)
        name = self.name_of(sid)
        for v in list(self.viewers):
            if v.sid == sid:
                ip = ip or v.ip
                await self.release_inputs(v)
                await v.send_json({"type": "kicked", "ban": ban})
                await v.ws.close()
        if ban and ip:
            STORE.bans[ip] = time.time() + 3600
        STORE.event("ban" if ban else "kick", name, ip, f"by {by}")
        await self.refresh()


HUB = Hub()


# ---------------------------------------------------------------- pages
async def index(request: web.Request):
    if not session_of(request):
        return web.FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


FAILS: dict[str, list[float]] = {}


async def login(request: web.Request):
    ip = client_ip(request)
    ua = request.headers.get("User-Agent", "")
    if STORE.banned(ip):
        return web.json_response({"ok": False, "error": "Доступ временно закрыт администратором."}, status=403)
    now = time.time()
    fails = [t for t in FAILS.get(ip, []) if now - t < 600]
    if len(fails) >= 10:
        return web.json_response({"ok": False, "error": "Слишком много попыток. Подождите 10 минут."}, status=429)
    data = await request.post()
    name = " ".join(str(data.get("name", "")).split())[:24]
    pw = str(data.get("password", ""))
    if not name:
        return web.json_response({"ok": False, "error": "Введите имя"}, status=400)
    role = "admin" if pw_ok(pw, "admin_password_salt", "admin_password_hash") else \
        "user" if pw_ok(pw, "password_salt", "password_hash") else None
    if role is None:
        fails.append(now)
        FAILS[ip] = fails
        STORE.event("login_failed", name, ip, short_device(ua))
        await asyncio.sleep(1)
        return web.json_response({"ok": False, "error": "Неверный пароль"}, status=401)
    FAILS.pop(ip, None)
    token = secrets.token_urlsafe(32)
    sess = {"id": secrets.token_hex(6), "name": name, "role": role, "ip": ip, "ua": ua,
            "approved": role == "admin" or STORE.settings.get("entry") == "open",
            "created": now_iso(), "expires": now + COOKIE_TTL}
    STORE.sessions[token] = sess
    STORE.save_sessions()
    STORE.event("login", name, ip, f"{'админ' if role == 'admin' else 'игрок'} · {short_device(ua)}"
                + ("" if sess["approved"] else " · ждёт одобрения"))
    STORE.user_touch(name, ip, ua, logins=1)
    resp = web.json_response({"ok": True})
    resp.set_cookie(COOKIE, token, max_age=COOKIE_TTL, httponly=True, secure=True, samesite="Lax")
    return resp


async def logout(request: web.Request):
    tok = request.cookies.get(COOKIE)
    s = STORE.sessions.pop(tok, None) if tok else None
    if s:
        STORE.save_sessions()
        STORE.event("logout", s["name"], client_ip(request))
    resp = web.json_response({"ok": True})
    resp.del_cookie(COOKIE)
    return resp


# ---------------------------------------------------------------- websockets
async def ws_agent(request: web.Request):
    h = request.headers.get("Authorization", "")
    if not hmac.compare_digest(h[7:] if h.startswith("Bearer ") else "", CFG["agent_token"]):
        raise web.HTTPUnauthorized()
    ws = web.WebSocketResponse(heartbeat=15, max_msg_size=0)
    await ws.prepare(request)
    if HUB.agent is not None and not HUB.agent.closed:
        await HUB.agent.close()
    HUB.agent = ws
    HUB.status = {"state": "idle", "detail": "agent connected"}
    STORE.event("agent_online", "", client_ip(request))
    await HUB.to_agent({"type": "record", "on": bool(STORE.settings.get("record"))})
    await HUB.broadcast_status()
    await HUB.reconcile()
    if HUB.viewers:
        HUB.ask_keyframe("agent reconnect")
    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                HUB.on_media(msg.data)
            elif msg.type == WSMsgType.TEXT:
                m = json.loads(msg.data)
                if m.get("type") == "status":
                    m.pop("type")
                    if m.get("preset") != HUB.status.get("preset") and HUB.status.get("preset"):
                        STORE.event("quality", "", "", f"{HUB.status.get('preset')} → {m.get('preset')}")
                    if m.get("recording_file") and m.get("recording_file") != HUB.status.get("recording_file"):
                        STORE.event("recording", "", "", m["recording_file"])
                    HUB.status = m
                    await HUB.broadcast_status()
    finally:
        if HUB.agent is ws:
            HUB.agent = None
            HUB.status = {"state": "offline", "detail": "home agent disconnected"}
            STORE.event("agent_offline")
            await HUB.broadcast_status()
    return ws


async def ws_view(request: web.Request):
    sess = session_of(request)
    if not sess or STORE.banned(client_ip(request)):
        raise web.HTTPUnauthorized()
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1 << 20)
    await ws.prepare(request)
    v = Viewer(ws, sess, client_ip(request), request.headers.get("User-Agent", ""))
    v.task = asyncio.ensure_future(v.pump())
    first_tab = not any(o.sid == v.sid for o in HUB.viewers)
    HUB.viewers.add(v)
    if first_tab:
        STORE.event("join" if v.approved() else "waiting", v.name, v.ip, short_device(v.ua))
        STORE.user_touch(v.name, v.ip, v.ua, visits=1)
    await HUB.refresh()
    if first_tab:
        await HUB.on_arrival(v)
    await HUB.reconcile()
    HUB.ask_keyframe("new viewer")
    is_admin = sess.get("role") == "admin"
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            m = json.loads(msg.data)
            t = m.get("type")
            if t in ("btn", "stick"):
                if not v.can_control():
                    continue
                if t == "btn":
                    (v.pressed.add if m.get("action") == "press" else v.pressed.discard)(str(m.get("name")))
                else:
                    st = str(m.get("stick"))
                    (v.sticks_active.add if (m.get("x") or m.get("y")) else v.sticks_active.discard)(st)
                HUB.last_input[v.sid] = HUB.last_activity[v.sid] = time.time()
                HUB.count_input(v, m)
                await HUB.to_agent(m)
            elif t == "active":
                HUB.last_activity[v.sid] = time.time()
            elif t == "ack":
                v.on_ack(int(m.get("ts", 0)))
            elif t == "hello":
                v.acks_seen = bool(m.get("acks"))
                if m.get("rtc") and HUB.rtc_on:  # the page is about to set up WebRTC: no media over the socket
                    v.ws_media, v.ws_media_off = False, time.time()
            elif t == "rtc_offer":
                await rtc_offer(v, str(m.get("sdp", "")))
            elif t == "media":  # the page says where it takes video/audio from: "rtc" or "ws" (fallback)
                await set_media_path(v, "rtc" if m.get("via") == "rtc" and v.rtc else "ws")
            elif t == "keyframe":
                v.wait_key = True
                HUB.ask_keyframe("viewer request")
            elif t == "want_play":
                if not v.approved():
                    continue
                if m.get("on"):
                    if v.sid not in HUB.requests and v.sid not in HUB.players:
                        HUB.requests[v.sid] = time.time()
                        STORE.event("wants_to_play", v.name, v.ip, f"в очереди {len(HUB.queue())}-й")
                else:
                    HUB.requests.pop(v.sid, None)
                await HUB.refresh()
                await HUB.advance("запрос на игру")
            elif t == "give_up":  # player hands control back voluntarily
                if v.sid in HUB.players:
                    HUB.players.discard(v.sid)
                    await HUB.release_inputs(v)
                    STORE.event("control", "", v.ip, f"{v.name} закончил играть")
                    await HUB.refresh()
                    await HUB.advance("игрок закончил")
            elif t in ("wake", "standby"):
                if v.can_control():
                    STORE.event(t, v.name, v.ip)
                    await HUB.to_agent({"type": t})
            elif t == "quality":
                if v.can_control() or is_admin:
                    STORE.event("quality_request", v.name, v.ip, str(m.get("preset")))
                    await HUB.to_agent({"type": "quality", "preset": str(m.get("preset", ""))})
            elif t == "ping":
                await v.send_json({"type": "pong", "t": m.get("t"), "lag": v.lag(), "via": v.via(),
                                   "rtc": v.rtc.info() if v.rtc else None, **HUB.public_status()})
            elif t == "admin" and is_admin:
                await admin_action(v, m)
    finally:
        HUB.viewers.discard(v)
        if v.task:
            v.task.cancel()
        if v.rtc:
            await v.rtc.close()
            v.rtc = None
        if not any(o.sid == v.sid for o in HUB.viewers):
            await HUB.release_inputs(v)
            HUB.requests.pop(v.sid, None)
            was_player = v.sid in HUB.players
            HUB.players.discard(v.sid)
            STORE.event("leave", v.name, v.ip, fmt_dur(time.time() - v.since) + (" · был игроком" if was_player else ""))
            STORE.user_touch(v.name)
            if was_player:
                await HUB.advance("игрок ушёл")
        await HUB.refresh()
        await HUB.reconcile()
    return ws


# ---------------------------------------------------------------- WebRTC signalling (over the viewer's WebSocket)
async def rtc_offer(v: Viewer, sdp: str):
    if v.rtc:
        await v.rtc.close()
        v.rtc = None
    if not HUB.rtc_on or not rtc.RtcPeer.can_accept():
        await set_media_path(v, "ws")
        await v.send_json({"type": "rtc_error", "error": "off" if not HUB.rtc_on else "busy"})
        return
    peer = rtc.RtcPeer(v.name, HUB.ask_keyframe_rtc, lambda p, st: asyncio.ensure_future(on_rtc_state(v, p, st)),
                       lambda: HUB.bps)
    v.rtc = peer
    try:
        answer = await peer.answer(sdp)
    except Exception as e:  # noqa: BLE001 — e.g. the browser offers no H.264
        log.warning("webrtc %s/%s: no answer: %s", v.name, v.ip, e)
        await peer.close()
        if v.rtc is peer:
            v.rtc = None
        await set_media_path(v, "ws")
        await v.send_json({"type": "rtc_error", "error": str(e)[:200]})
        return
    await v.send_json({"type": "rtc_answer", "sdp": answer})


async def on_rtc_state(v: Viewer, peer: rtc.RtcPeer, st: str):
    if v.rtc is not peer:
        return
    log.info("webrtc %s/%s: %s", v.name, v.ip, st)
    await v.send_json({"type": "rtc_state", "state": st})
    if st in ("failed", "closed"):
        v.rtc = None
        await peer.close()
        await set_media_path(v, "ws")  # never leave a viewer without a picture; the page may retry WebRTC
    elif st == "connected":
        STORE.event("webrtc", v.name, v.ip, short_device(v.ua))
        await HUB.push_admin(HUB.admin_state())


async def set_media_path(v: Viewer, via: str):
    if via == "ws" and not v.ws_media:
        v.ws_media = True
        v.wait_key = True
        v.congested = False
        v.inflight.clear()
        HUB.ask_keyframe("viewer back on websocket", force=True)
        if v.rtc and v.rtc.state != "connected":
            await v.rtc.close()
            v.rtc = None
    elif via == "rtc":
        v.ws_media, v.ws_media_off = False, time.time()
        while not v.q.empty():  # nothing stale left for the socket
            v.q.get_nowait()


async def rtc_stats_loop():
    """WebRTC viewers: loss reported by the browser (RTCP) → the same 'congestion' hint the WebSocket path gives.
    Safety net: a page that turned the socket copy off but has no working WebRTC after 20 s gets it back."""
    while True:
        await asyncio.sleep(3)
        try:
            for v in list(HUB.viewers):
                if (not v.ws_media and time.time() - v.ws_media_off > 20
                        and (v.rtc is None or v.rtc.state != "connected")):
                    log.info("viewer %s/%s: no WebRTC after 20 s — media back on the websocket", v.name, v.ip)
                    await set_media_path(v, "ws")
                p = v.rtc
                if p and p.state == "connected" and p.loss_pct >= 8 and time.time() - v.last_congestion > 10:
                    v.last_congestion = time.time()
                    v.congestion_events += 1
                    log.info("viewer %s/%s: webrtc loss %.1f%%, rtt %d ms", v.name, v.ip, p.loss_pct, p.rtt_ms)
                    await v.send_json({"type": "congestion", "count": v.congestion_events, "via": "webrtc",
                                       "loss": p.loss_pct})
        except Exception as e:  # noqa: BLE001
            log.warning("rtc stats: %s", e)


async def admin_action(v: Viewer, m: dict):
    a, sid = m.get("action"), str(m.get("id", ""))
    by = v.name
    if a == "grant":
        await HUB.set_player(sid, by)
    elif a == "revoke":
        # take control away AND keep it away: autoplay / the queue won't hand it back until the admin grants again
        targets = {sid} if sid else set(HUB.players)
        for t in targets:
            s = STORE.session_by_id(t)
            if s:
                s["no_control"] = True
            HUB.requests.pop(t, None)
            STORE.event("revoked", HUB.name_of(t), "", f"by {by}")
        STORE.save_sessions()
        HUB.players -= targets
        for o in list(HUB.viewers):
            if o.sid in targets:
                await HUB.release_inputs(o)
        await HUB.refresh()
        await HUB.advance("админ забрал управление")
    elif a == "restore":  # lift a revoke without giving control right now
        s = STORE.session_by_id(sid)
        if s and s.pop("no_control", None):
            STORE.save_sessions()
            STORE.event("restored", s["name"], "", f"by {by}")
        await HUB.refresh()
        for o in list(HUB.viewers):
            if o.sid == sid:
                await HUB.on_arrival(o)
                break
    elif a in ("approve", "deny"):
        for s in STORE.sessions.values():
            if s["id"] == sid:
                if a == "approve":
                    s["approved"] = True
                    STORE.event("approved", s["name"], s.get("ip", ""), f"by {by}")
                STORE.save_sessions()
        if a == "deny":
            await HUB.kick(sid, by)
            return
        await HUB.refresh()
        await HUB.reconcile()
        HUB.ask_keyframe("viewer approved", force=True)
        for o in list(HUB.viewers):
            if o.sid == sid:
                o.wait_key = True
        for o in list(HUB.viewers):
            if o.sid == sid:
                await HUB.on_arrival(o)
                break
    elif a in ("kick", "ban"):
        await HUB.kick(sid, by, ban=a == "ban")
        await HUB.advance("игрока выкинули")
    elif a == "unban":
        STORE.bans.pop(str(m.get("ip", "")), None)
        STORE.event("unban", "", str(m.get("ip", "")), f"by {by}")
        await HUB.refresh()
    elif a == "settings":
        changed = []
        for k, allowed in (("entry", ("open", "approval")), ("control", ("granted", "all")),
                           ("queue", ("auto", "manual")), ("idle_min", (0, 3, 5, 10, 20)),
                           ("autoplay", (True, False)), ("record", (True, False))):
            val = m.get(k)
            if val is None:
                continue
            if k == "idle_min":
                val = int(val)
            elif k in ("autoplay", "record"):
                val = val in (True, "on", "true", "1", 1)
            if val in allowed and STORE.settings.get(k) != val:
                STORE.settings[k] = val
                changed.append(f"{k}={val}")
        if changed:
            STORE.save_settings()
            STORE.event("settings", by, v.ip, ", ".join(changed))
            if any(c.startswith("record=") for c in changed):
                await HUB.to_agent({"type": "record", "on": bool(STORE.settings["record"])})
            if STORE.settings["control"] == "granted":
                for o in list(HUB.viewers):
                    if not o.can_control():
                        await HUB.release_inputs(o)
        await HUB.refresh()
        await HUB.advance("настройки")


# ---------------------------------------------------------------- HTTP API (scripts / Claude)
def need_admin(handler):
    async def wrapped(request: web.Request):
        s = session_of(request)
        if not s or s.get("role") != "admin":
            raise web.HTTPUnauthorized()
        return await handler(request)
    return wrapped


async def api_status(request: web.Request):
    s = session_of(request)
    if not s:
        raise web.HTTPUnauthorized()
    return web.json_response(HUB.public_status())


@need_admin
async def api_snapshot(request: web.Request):
    data = await HUB.snapshot(int(request.query.get("q", 80)))
    if not data:
        return web.json_response({"error": "no frame", **HUB.public_status()}, status=503)
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"})


@need_admin
async def api_input(request: web.Request):
    """Body: a single input object or {"seq": [...]} with optional {"wait": seconds} steps."""
    body = await request.json()
    seq = body.get("seq") if isinstance(body, dict) and "seq" in body else [body]
    HUB.lease(300)
    await HUB.reconcile()
    for step in seq:
        if "wait" in step:
            await asyncio.sleep(min(float(step["wait"]), 30))
            continue
        if step.get("type") in ("btn", "stick"):
            if not await HUB.to_agent(step):
                return web.json_response({"ok": False, "error": "agent offline"}, status=503)
    return web.json_response({"ok": True})


@need_admin
async def api_power(request: web.Request):
    action = request.match_info["action"]
    if action == "on":
        HUB.lease(600)
        await HUB.reconcile()
        await HUB.to_agent({"type": "wake"})
    elif action == "standby":
        await HUB.to_agent({"type": "standby"})
    elif action == "stream-off":
        HUB.lease_until = 0
        await HUB.reconcile()
    return web.json_response({"ok": True, **HUB.public_status()})


@need_admin
async def api_admin(request: web.Request):
    return web.json_response(HUB.admin_state())


@need_admin
async def api_users(request: web.Request):
    """Long-term history of everyone who ever logged in: IPs (country / ISP), devices, play time, button counts."""
    return web.json_response(sorted(STORE.users.values(), key=lambda u: u.get("last", ""), reverse=True))


class _ApiAdmin:
    """Stands in for an admin viewer when an admin action comes over plain HTTP (CLI / scripts)."""

    def __init__(self, name: str, ip: str):
        self.name, self.ip = name, ip


@need_admin
async def api_admin_action(request: web.Request):
    """Same actions as the admin panel: {"action": "grant|revoke|approve|deny|kick|ban|unban|settings", ...}."""
    m = await request.json()
    s = session_of(request) or {}
    await admin_action(_ApiAdmin(s.get("name", "API"), client_ip(request)), m)
    return web.json_response(HUB.admin_state())


def make_app() -> web.Application:
    global STORE
    STORE = Store()
    app = web.Application(client_max_size=1 << 20)
    app.router.add_get("/", index)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/ws/agent", ws_agent)
    app.router.add_get("/ws/view", ws_view)
    app.router.add_get("/api/status", api_status)
    app.router.add_get("/api/snapshot.jpg", api_snapshot)
    app.router.add_post("/api/input", api_input)
    app.router.add_post("/api/power/{action}", api_power)
    app.router.add_get("/api/admin", api_admin)
    app.router.add_post("/api/admin", api_admin_action)
    app.router.add_get("/api/users", api_users)
    app.router.add_static("/static/", STATIC, append_version=False)

    async def start_bg(app_):
        app_["watchdog"] = asyncio.create_task(HUB.watchdog())
        HUB.rtc_on = rtc.setup(CFG)
        if HUB.rtc_on:
            app_["rtc_stats"] = asyncio.create_task(rtc_stats_loop())

    app.on_startup.append(start_bg)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host=CFG.get("host", "127.0.0.1"), port=int(CFG.get("port", 8770)), print=None)
