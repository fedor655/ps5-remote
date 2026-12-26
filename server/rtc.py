"""PS5 Remote — video/audio to browsers over WebRTC (RTP over UDP), without transcoding.

Why: over the WebSocket (TCP) one lost packet holds back everything behind it (head-of-line blocking), so on a
mobile or VPN link the picture freezes for whole seconds. With RTP over UDP a loss costs one packet: the browser
asks for it again (NACK), and if a frame is still broken it asks for a keyframe (PLI), which we turn into a Takion
IDR request at the PS5 (the console never sends periodic keyframes — without this the picture would not recover).

Why aiortc inside the relay, and not a separate media server (mediamtx / Pion):
- the relay already decides who may watch (password, approval, kick, ban) — no second auth system;
- signalling (SDP offer/answer) rides on the viewer's existing WebSocket;
- PLI/FIR from a browser must reach the PS5 as an IDR request: here it is one callback into Hub.ask_keyframe,
  a stand-alone media server would answer it itself or drop it;
- no transcoding (1 vCPU): H.264 access units and Opus packets are handed to aiortc as already encoded
  av.Packet objects, aiortc only cuts them into RTP (FU-A / STAP-A), encrypts (SRTP) and resends on NACK.

Network: the server has a public IP, so it needs no STUN/TURN. It offers host candidates on its public addresses
in a narrow UDP port range (open in ufw); a browser behind NAT / VPN sends ICE checks there and the server learns
the browser's address from them (peer-reflexive candidate). TURN would only help where UDP is blocked; it would
relay over TCP/TLS and bring the head-of-line blocking back, so such viewers simply stay on the WebSocket path.

aiortc / aioice are pinned (server/requirements.txt); the few private hooks used here are listed in setup().
"""
from __future__ import annotations

import asyncio
import fractions
import ipaddress
import logging
import os
import random
import socket
import time
import uuid
from typing import Callable

log = logging.getLogger("relay.rtc")

try:
    import av
    import aioice.ice
    import aiortc.codecs
    import aiortc.codecs.h264
    import aiortc.rtcrtpsender
    from aiortc import (RTCConfiguration, RTCPeerConnection, RTCRtpSender, RTCSessionDescription)
    from aiortc.mediastreams import MediaStreamError, MediaStreamTrack
    from aiortc.rtcrtpparameters import RTCRtcpFeedback, RTCRtpCodecParameters
    AVAILABLE, IMPORT_ERROR = True, ""
except ImportError as _e:  # the relay still works without it — WebSocket only
    AVAILABLE, IMPORT_ERROR = False, str(_e)
    MediaStreamTrack = object  # type: ignore[assignment,misc]

VIDEO_TB = fractions.Fraction(1, 90000)
AUDIO_TB = fractions.Fraction(1, 48000)
RTP_PAYLOAD_MAX = 1200      # RTP payload; +headers+SRTP ≈ 1250 B on the wire, fits VPN tunnels with MTU 1280+
NACK_HISTORY = 1024         # packets kept for resending (~1 s at 10 Mbit/s); aiortc's default 128 is ~0.1 s
CONNECT_TIMEOUT = 25        # a peer that hasn't connected by then is dropped (the page falls back to WebSocket)
TRACK_BACKLOG = 30          # frames queued for one viewer before we drop to the next keyframe
PACE_BURST = 64_000         # bytes a viewer may get back-to-back; beyond that video is paced
PACE_MIN_BPS = 15_000_000   # pacing rate floor; normally 3× the stream's own bitrate
RESEND_SHARE = 0.5          # resends may use at most half the stream's bitrate on top of it...
RESEND_MAX = 2              # ...and each packet is resent at most twice: on a link narrower than the stream
                            # unlimited NACK resends only clog it further (seen in tests: 190 000 resends, 0.5 fps)

_ips: list[str] = []
_ports: tuple[int, int] = (0, 0)
_max_peers = 20
_ready = False


# ---------------------------------------------------------------- setup (version-pinned library hooks)
def _public_addresses() -> list[str]:
    """Global unicast addresses of this host (the relay's public IP); empty on a NATed dev machine."""
    out = []
    try:
        import ifaddr  # noqa: PLC0415 — aioice dependency
        for ad in ifaddr.get_adapters():
            for ip in ad.ips:
                addr = ip.ip if isinstance(ip.ip, str) else ip.ip[0]
                try:
                    if ipaddress.ip_address(addr).is_global:
                        out.append(addr)
                except ValueError:
                    pass
    except Exception as e:  # noqa: BLE001
        log.warning("cannot list interfaces: %s", e)
    return out


def setup(cfg: dict) -> bool:
    """Configure aiortc for passthrough streaming. Returns False if WebRTC is off or unavailable."""
    global _ips, _ports, _max_peers, _ready
    if not AVAILABLE:
        log.warning("WebRTC off: %s (pip install -r requirements.txt)", IMPORT_ERROR)
        return False
    if not cfg.get("webrtc", True):
        log.info("WebRTC off in config")
        return False
    lo, hi = cfg.get("rtc_ports", [40000, 40099])
    _ports = (int(lo), int(hi))
    _max_peers = int(cfg.get("rtc_max_peers", 20))
    env_ips = os.environ.get("PS5_RTC_IPS", "")  # local tests: e.g. 127.0.0.1
    _ips = [a.strip() for a in env_ips.split(",") if a.strip()] or list(cfg.get("rtc_ips") or _public_addresses())

    # 1) NACK resend history and RTP payload size (module globals read at run time)
    aiortc.rtcrtpsender.RTP_HISTORY_SIZE = NACK_HISTORY
    aiortc.codecs.h264.PACKET_MAX = RTP_PAYLOAD_MAX

    # 2) Video codecs we can send: H.264 only (the PS5 stream), every profile a browser may offer. The SDP profile
    #    is just a label for the decoder; we prefer Main because that is what the PS5 actually sends.
    video = aiortc.codecs.CODECS["video"]
    video.clear()
    pt = 97
    for profile in ("4d001f", "42e01f", "42001f", "64001f"):
        video.append(RTCRtpCodecParameters(
            mimeType="video/H264", clockRate=90000, payloadType=pt,
            rtcpFeedback=[RTCRtcpFeedback(type="nack"), RTCRtcpFeedback(type="nack", parameter="pli"),
                          RTCRtcpFeedback(type="ccm", parameter="fir"), RTCRtcpFeedback(type="goog-remb")],
            parameters={"level-asymmetry-allowed": "1", "packetization-mode": "1", "profile-level-id": profile}))
        video.append(RTCRtpCodecParameters(mimeType="video/rtx", clockRate=90000, payloadType=pt + 1,
                                           parameters={"apt": pt}))
        pt += 2

    # 3) ICE host candidates only on our public address(es) and only in the UDP port range open in ufw
    if _ips:
        aioice.ice.get_host_addresses = _host_addresses
    if not getattr(aioice.ice.Connection.get_component_candidates, "_ps5", False):
        orig = aioice.ice.Connection.get_component_candidates

        async def component_candidates(self, component: int, addresses: list[str], timeout: int = 5):
            if self.stun_server or self.turn_server or not _ports[0]:  # never the case in the relay
                return await orig(self, component, addresses, timeout)
            return await _host_candidates(self, component, addresses)

        component_candidates._ps5 = True  # type: ignore[attr-defined]
        aioice.ice.Connection.get_component_candidates = component_candidates
    _ready = True
    log.info("WebRTC on: candidates %s, UDP %d-%d, up to %d viewers", _ips or "all interfaces", *_ports, _max_peers)
    return True


def _host_addresses(use_ipv4: bool, use_ipv6: bool) -> list[str]:
    return [a for a in _ips if (use_ipv6 if ":" in a else use_ipv4)]


async def _bind_in_range(factory, address: str):
    loop = asyncio.get_running_loop()
    lo, hi = _ports
    n = hi - lo + 1
    first = random.randrange(n)
    for i in range(n):
        try:
            return await loop.create_datagram_endpoint(factory, local_addr=(address, lo + (first + i) % n))
        except OSError:
            continue
    raise OSError(f"no free UDP port in {lo}-{hi} on {address}")


async def _host_candidates(conn, component: int, addresses: list[str]):
    """Same as aioice's host-candidate gathering, but binding inside our port range."""
    candidates = []
    for address in addresses:
        try:
            transport, protocol = await _bind_in_range(lambda: aioice.ice.StunProtocol(conn), address)
        except OSError as e:
            log.warning("ICE: %s", e)
            continue
        sock = transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 262144)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        host, port = transport.get_extra_info("sockname")[:2]
        protocol.local_candidate = aioice.ice.Candidate(
            foundation=aioice.ice.candidate_foundation("host", "udp", host), component=component, transport="udp",
            priority=aioice.ice.candidate_priority(component, "host"), host=host, port=port, type="host")
        conn._protocols.append(protocol)
        candidates.append(protocol.local_candidate)
    return candidates


def clean_offer(sdp: str) -> str:
    """Drop what the server can't use from a browser's offer.

    - mDNS ('xxxx.local') host candidates: unreachable from the internet, and resolving them makes aioice open a
      multicast socket;
    - a=end-of-candidates (Firefox): with no usable candidate left aioice would give up at once, while the
      browser's checks — which tell us its real (NAT) address — are about to arrive.
    """
    out = []
    for line in sdp.splitlines():
        if line.startswith("a=candidate:") and ".local " in line:
            continue
        if line.strip() == "a=end-of-candidates":
            continue
        out.append(line)
    return "\r\n".join(out) + "\r\n"


# ---------------------------------------------------------------- timestamps (shared by all viewers)
def opus_samples(pkt: bytes) -> int:
    """Samples (at 48 kHz) in one Opus packet, from its TOC byte (RFC 6716 §3.1)."""
    if not pkt:
        return 480
    toc = pkt[0]
    cfg, code = toc >> 3, toc & 3
    if cfg < 12:
        size = (480, 960, 1920, 2880)[cfg & 3]
    elif cfg < 16:
        size = (480, 960)[cfg & 1]
    else:
        size = (120, 240, 480, 960)[cfg & 3]
    frames = 1 if code == 0 else 2 if code in (1, 2) else (pkt[1] & 0x3F if len(pkt) > 1 else 1)
    return size * max(1, frames)


class Clock:
    """RTP timestamps that only ever move forward, even when the home agent restarts (its ms clock resets).

    Video: deltas of the agent's capture timestamps (so the browser's jitter buffer sees the real frame cadence).
    Audio: sample counting from the Opus TOC (duplicate ms timestamps would make the browser drop packets),
    re-synced to the wall clock after a gap.
    """

    def __init__(self):
        self.v_pts = 0
        self.v_last: int | None = None
        self.v_wall = 0.0
        self.a_pts = 0
        self.a_wall = 0.0

    def video(self, ts_ms: int) -> int:
        now = time.monotonic()
        if self.v_last is not None:
            d = ((ts_ms - self.v_last + 0x80000000) & 0xFFFFFFFF) - 0x80000000
            if not 0 <= d < 2000:  # agent restarted / clock jumped: use the wall clock
                d = int((now - self.v_wall) * 1000)
            self.v_pts += max(1, d) * 90
        self.v_last, self.v_wall = ts_ms, now
        return self.v_pts

    def audio(self, pkt: bytes) -> int:
        now = time.monotonic()
        gap = now - self.a_wall
        if self.a_wall and gap > 0.2:  # silence / reconnect: keep RTP time roughly in step with real time
            self.a_pts += int((gap - 0.01) * 48000)
        pts = self.a_pts
        self.a_pts += opus_samples(pkt)
        self.a_wall = now
        return pts


# ---------------------------------------------------------------- per-viewer pieces
class PassTrack(MediaStreamTrack):
    """Hands already-encoded packets to aiortc's RTP sender (no decoding, no encoding)."""

    def __init__(self, kind: str):
        super().__init__()
        self.kind = kind
        self.q: asyncio.Queue = asyncio.Queue()
        self.open = False      # only once the peer is connected — no stale backlog on connect
        self.wait_key = True

    def put(self, pkt, key: bool = False) -> bool:
        """Queue one packet; returns False if the viewer needs a keyframe to (re)start."""
        if not self.open:
            return True
        if self.kind == "video":
            if self.q.qsize() > TRACK_BACKLOG:  # sender is stuck (should not happen with UDP) — restart clean
                while not self.q.empty():
                    self.q.get_nowait()
                self.wait_key = True
            if self.wait_key:
                if not key:
                    return False
                self.wait_key = False
        self.q.put_nowait(pkt)
        return True

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        return await self.q.get()


class Pacer:
    """Token bucket in front of one peer's SRTP sender: a 200 KB keyframe leaves as a quick stream of packets
    instead of one burst, which shallow buffers on mobile / VPN paths would drop. Audio is never delayed."""

    def __init__(self, send: Callable, rate_bps: Callable[[], float], audio_pt: int | None):
        self.send, self.rate_bps, self.audio_pt = send, rate_bps, audio_pt
        self.tokens = float(PACE_BURST)
        self.t = time.monotonic()

    async def __call__(self, data: bytes):
        # RTP video (and its resends) only: RTCP has packet types 192–223 in the 2nd byte, audio its own payload type
        if len(data) > 1 and not 192 <= data[1] <= 223 and (data[1] & 0x7F) != self.audio_pt:
            rate = max(PACE_MIN_BPS, self.rate_bps()) / 8
            now = time.monotonic()
            self.tokens = min(PACE_BURST, self.tokens + (now - self.t) * rate)
            self.t = now
            if self.tokens < len(data):
                await asyncio.sleep((len(data) - self.tokens) / rate)
                now = time.monotonic()
                self.tokens = min(PACE_BURST, self.tokens + (now - self.t) * rate)
                self.t = now
            self.tokens -= len(data)
        await self.send(data)


class RtcPeer:
    """One browser tab's WebRTC connection (send-only: video + audio)."""

    count = 0

    def __init__(self, name: str, on_keyframe: Callable[[str], None], on_state: Callable[["RtcPeer", str], None],
                 stream_bps: Callable[[], float]):
        self.name = name
        self.on_keyframe, self.on_state, self.stream_bps = on_keyframe, on_state, stream_bps
        self.pc: RTCPeerConnection | None = None
        self.video = PassTrack("video")
        self.audio = PassTrack("audio")
        self.vsender = None
        self.state = "new"
        self.created = time.monotonic()
        self.pli = 0
        self.nacks = 0
        self.rtt_ms = 0
        self.loss_pct = 0.0
        self.lost_total = 0
        self.resend_skipped = 0
        self._resent: dict[int, int] = {}  # seq → times resent (recent packets only)
        self._budget = 0.0
        self._budget_t = time.monotonic()
        self._tasks: list[asyncio.Task] = []

    @staticmethod
    def can_accept() -> bool:
        return _ready and RtcPeer.count < _max_peers

    async def answer(self, offer_sdp: str) -> str:
        # No STUN/TURN (public IP). Default bundle policy: answering a BUNDLE offer, aiortc merges the transports
        # itself and keeps the candidates of the first m-line (MAX_BUNDLE would take them from the last one —
        # Firefox's 'bundle-only' audio line, which has none).
        pc = self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        RtcPeer.count += 1
        vt = pc.addTransceiver(self.video, direction="sendonly")
        at = pc.addTransceiver(self.audio, direction="sendonly")
        caps = RTCRtpSender.getCapabilities("video").codecs
        vt.setCodecPreferences([c for c in caps if c.mimeType.lower() in ("video/h264", "video/rtx")])
        at.setCodecPreferences([c for c in RTCRtpSender.getCapabilities("audio").codecs
                                if c.mimeType.lower() == "audio/opus"])
        # Separate MediaStream ids → the browser doesn't lip-sync audio and video (sync would add delay to
        # whichever is faster; the WebSocket path doesn't sync either).
        at.sender._stream_id = str(uuid.uuid4())

        @pc.on("connectionstatechange")
        async def _changed():
            self._set_state(pc.connectionState)

        await pc.setRemoteDescription(RTCSessionDescription(sdp=clean_offer(offer_sdp), type="offer"))
        await pc.setLocalDescription(await pc.createAnswer())

        self.vsender = vt.sender
        # PLI / FIR from the browser → keyframe from the PS5 (aiortc would only flag its own encoder)
        vt.sender._send_keyframe = self._pli
        orig_resend = vt.sender._retransmit

        async def resend(seq: int):
            if not self._may_resend(seq):
                self.resend_skipped += 1
                return
            self.nacks += 1
            await orig_resend(seq)

        vt.sender._retransmit = resend
        dtls = vt.sender.transport
        audio_pt = at._codecs[0].payloadType if getattr(at, "_codecs", None) else None
        dtls._send_rtp = Pacer(dtls._send_rtp, self.stream_bps, audio_pt)
        self._tasks.append(asyncio.ensure_future(self._watch()))
        return pc.localDescription.sdp

    def _may_resend(self, seq: int) -> bool:
        now = time.monotonic()
        rate = max(PACE_MIN_BPS / 3, self.stream_bps()) * RESEND_SHARE / 8
        self._budget = min(rate * 0.5, self._budget + (now - self._budget_t) * rate)  # up to 0.5 s of budget
        self._budget_t = now
        n = self._resent.get(seq, 0)
        if n >= RESEND_MAX or self._budget < 1200:
            return False
        self._budget -= 1200
        self._resent[seq] = n + 1
        if len(self._resent) > 4 * NACK_HISTORY:
            for k in list(self._resent)[:2 * NACK_HISTORY]:
                del self._resent[k]
        return True

    def _pli(self):
        self.pli += 1
        self.on_keyframe("webrtc pli")

    def _set_state(self, st: str):
        if st == self.state:
            return
        self.state = st
        if st == "connected":
            self.video.wait_key = True
            self.video.open = self.audio.open = True
            self.on_keyframe("webrtc connected")
        elif st in ("failed", "closed"):
            self.video.open = self.audio.open = False
        self.on_state(self, st)

    async def _watch(self):
        """Drop peers that never connect; keep RTT / loss fresh for the admin panel and congestion hints."""
        try:
            while True:
                await asyncio.sleep(2)
                if self.pc is None:
                    return
                if self.state != "connected":
                    if time.monotonic() - self.created > CONNECT_TIMEOUT:
                        log.info("webrtc %s: no connection in %d s — closing", self.name, CONNECT_TIMEOUT)
                        self._set_state("failed")
                        await self.close()
                        return
                    continue
                try:
                    stats = await self.vsender.getStats()
                except Exception:  # noqa: BLE001
                    continue
                for s in stats.values():
                    if getattr(s, "type", "") == "remote-inbound-rtp":
                        if s.roundTripTime:
                            self.rtt_ms = max(0, int(s.roundTripTime * 1000))
                        self.loss_pct = round((s.fractionLost or 0) * 100 / 256, 1)
                        self.lost_total = s.packetsLost or 0
        except asyncio.CancelledError:
            pass

    def push_video(self, pkt, key: bool):
        if not self.video.put(pkt, key):
            self.on_keyframe("webrtc viewer waiting")

    def push_audio(self, pkt):
        self.audio.put(pkt)

    async def close(self):
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()
        pc, self.pc = self.pc, None
        if pc is not None:
            RtcPeer.count -= 1
            self.video.open = self.audio.open = False
            try:
                await pc.close()
            except Exception as e:  # noqa: BLE001
                log.debug("pc close: %s", e)

    def info(self) -> dict:
        return {"state": self.state, "rtt": self.rtt_ms, "loss": self.loss_pct, "lost": self.lost_total,
                "nacks": self.nacks, "nacks_skipped": self.resend_skipped, "pli": self.pli}


def make_packet(data: bytes, pts: int, tb) -> "av.Packet":
    """One encoded frame for every viewer's sender (read-only, shared)."""
    p = av.Packet(data)
    p.pts = pts
    p.time_base = tb
    return p
