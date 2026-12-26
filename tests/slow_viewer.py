import asyncio, json, struct, sys, time, aiohttp
PW = open(sys.argv[1], encoding="utf-8").read().splitlines()[1].strip()
async def main():
    async with aiohttp.ClientSession() as s:
        r = await s.post("http://127.0.0.1:8770/login", data={"name": "Медленный", "password": PW}); print("login", r.status); ck = r.cookies["ps5r"].value
        ws = await s.ws_connect("http://127.0.0.1:8770/ws/view", headers={"Cookie": "ps5r=" + ck}); await ws.send_str(json.dumps({"type":"hello","acks":True}))
        last = None; t0 = time.time(); n = 0; cong = 0; maxlag = 0
        async def acker():
            while True:
                await asyncio.sleep(0.1)
                if last is not None: await ws.send_str(json.dumps({"type": "ack", "ts": last}))
        async def pinger():
            nonlocal maxlag
            while True:
                await asyncio.sleep(1)
                await ws.send_str(json.dumps({"type": "ping", "t": 0}))
        asyncio.create_task(acker()); asyncio.create_task(pinger())
        while time.time() - t0 < 20:
            m = await ws.receive()
            if m.type == aiohttp.WSMsgType.BINARY:
                if m.data[0] == 1: last = struct.unpack_from("!I", m.data, 2)[0]; n += 1
                await asyncio.sleep(0.05 if (m.data[0] == 1 and time.time() - t0 < 12) else 0)  # video at 20 fps for 12 s
            elif m.type == aiohttp.WSMsgType.TEXT:
                j = json.loads(m.data)
                if j.get("type") == "congestion": cong += 1
                if j.get("type") == "pong": maxlag = max(maxlag, j.get("lag", 0)); print(f"t={time.time()-t0:4.1f}s video_frames={n} server_lag={j.get('lag')}ms congestion_msgs={cong}")
asyncio.run(main())
