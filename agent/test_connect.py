"""Connect to the PS5 with the imported registration, grab ~5 s of raw H.264 + one decoded frame."""
import asyncio, json, logging, sys, time
from pathlib import Path
import av
from pyremoteplay.session import Session
from pyremoteplay.receiver import AVReceiver

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
HERE = Path(__file__).parent
cfg = json.loads((HERE / "console.json").read_text())
HOST = sys.argv[1] if len(sys.argv) > 1 else "192.168.1.50"

profile = {"hosts": {cfg["host_id"]: {"type": cfg["host_type"], "data": {
    "RegistKey": bytes.fromhex(cfg["regist_key_raw"]).rstrip(b"\0").hex(),
    "RP-Key": cfg["rp_key"]}}}}

class RawReceiver(AVReceiver):
    def __init__(self):
        super().__init__()
        self.v = 0; self.a = 0; self.bytes = 0
        self.out = open(HERE / "sample.h264", "wb")
        self.dec = None; self.saved = False
    def handle_video_data(self, buf):
        self.v += 1; self.bytes += len(buf); self.out.write(buf)
        if not self.saved:
            if self.dec is None:
                self.dec = av.codec.CodecContext.create("h264", "r")
            try:
                for f in self.dec.decode(av.packet.Packet(buf)):
                    f.to_image().save(HERE / "frame.png"); self.saved = True
            except Exception as e:
                logging.warning("decode: %s", e)
    def _get_video_codec(self):
        self._video_decoder = None
    def handle_audio_data(self, buf):
        self.a += 1
    def handle_video(self, frame): pass
    def handle_audio(self, frame): pass

async def main():
    rcv = RawReceiver()
    s = Session(HOST, profile, receiver=rcv, resolution="720p", fps="high", quality="default", codec="h264")
    ok = await s.start(wakeup=False)
    print("start ->", ok, "error:", s.error)
    if not ok:
        return
    ready = await s.async_wait(15)
    print("ready ->", ready, "state:", s.state)
    t0 = time.time()
    while time.time() - t0 < 6 and not s.is_stopped:
        await asyncio.sleep(1)
        print(f"video pkts={rcv.v} audio pkts={rcv.a} kB={rcv.bytes//1024} saved_frame={rcv.saved}")
    s.stop()
    rcv.out.close()

asyncio.run(main())
