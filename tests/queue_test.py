"""Two fake players against the local relay: login → wait approval → queue → control handover."""
import asyncio, json, sys, time
import aiohttp

PW = open(sys.argv[1], encoding="utf-8").read().splitlines()[1].strip()
BASE = "http://127.0.0.1:8770/"
T0 = time.time()


def say(who, *a):
    print(f"[{time.time() - T0:5.1f}s] {who}:", *a, flush=True)


async def player(name, script):
    async with aiohttp.ClientSession() as s:
        r = await s.post(BASE + "login", data={"name": name, "password": PW})
        ck = r.cookies["ps5r"].value
        ws = await s.ws_connect(BASE + "ws/view", headers={"Cookie": "ps5r=" + ck})
        await ws.send_str(json.dumps({"type": "hello", "acks": True}))
        me = {}

        async def reader():
            async for m in ws:
                if m.type == aiohttp.WSMsgType.TEXT:
                    j = json.loads(m.data)
                    if j["type"] == "you":
                        key = (j["approved"], j["can_control"], j["requested"], j["queue_pos"], j["player"])
                        if key != me.get("key"):
                            me["key"] = key
                            me.update(j)
                            say(name, f"approved={j['approved']} control={j['can_control']} queue_pos={j['queue_pos']} player='{j['player']}'")
                    elif j["type"] in ("afk", "kicked"):
                        say(name, j)
            say(name, "socket closed")

        asyncio.create_task(reader())
        await script(ws, me)
        await asyncio.sleep(1)
        await ws.close()


async def until(me, cond, t=60):
    end = time.time() + t
    while time.time() < end and not cond(me):
        await asyncio.sleep(0.2)
    return cond(me)


async def sasha(ws, me):
    ok = await until(me, lambda m: m.get("approved"))
    say("Саша", "approved" if ok else "NOT approved in time")
    await ws.send_str(json.dumps({"type": "want_play", "on": True}))
    await until(me, lambda m: m.get("can_control"), 10)
    pass  # no real button presses: another agent is using the console
    await asyncio.sleep(12)  # let Petya queue up
    say("Саша", "gives up")
    await ws.send_str(json.dumps({"type": "give_up"}))
    await asyncio.sleep(4)


async def petya(ws, me):
    await asyncio.sleep(3)
    ok = await until(me, lambda m: m.get("approved"))
    say("Петя", "approved" if ok else "NOT approved in time")
    await ws.send_str(json.dumps({"type": "want_play", "on": True}))
    got = await until(me, lambda m: m.get("can_control"), 30)
    say("Петя", "GOT CONTROL" if got else "never got control")


async def main():
    await asyncio.gather(player("Саша", sasha), player("Петя", petya))

asyncio.run(main())
