"""Local relay test: autoplay on join, queue, sticky revoke, re-grant, per-person history and 'played' events.

    (start a local relay first: cd server && ../.venv/Scripts/python relay.py)
    python tests/autoplay_test.py ПАРОЛЬ_ОТ_САЙТА.txt
Doesn't need the home agent: no video, button presses go nowhere.
"""
import asyncio, json, sys, time
from pathlib import Path
import aiohttp

ROOT = Path(__file__).resolve().parent.parent
PW = open(sys.argv[1], encoding="utf-8").read().splitlines()[1].strip()
BASE = "http://127.0.0.1:8770/"
API = {"Authorization": "Bearer " + json.loads((ROOT / "tools" / "token.json").read_text())["api_token"]}
OK = True


def check(cond, what):
    global OK
    print(("  ok   " if cond else "  FAIL ") + what, flush=True)
    OK = OK and cond


class Player:
    def __init__(self, name):
        self.name, self.me, self.ws, self.s = name, {}, None, None

    async def join(self):
        self.s = aiohttp.ClientSession()
        if not getattr(self, "ck", None):
            r = await self.s.post(BASE + "login", data={"name": self.name, "password": PW})
            self.ck = r.cookies["ps5r"].value
        self.ws = await self.s.ws_connect(BASE + "ws/view", headers={"Cookie": "ps5r=" + self.ck})
        await self.ws.send_str(json.dumps({"type": "hello", "acks": True}))
        asyncio.create_task(self._read())
        await asyncio.sleep(0.8)

    async def _read(self):
        async for m in self.ws:
            if m.type == aiohttp.WSMsgType.TEXT:
                j = json.loads(m.data)
                if j["type"] == "you":
                    self.me = j

    async def press(self, *names):
        for n in names:
            await self.ws.send_str(json.dumps({"type": "btn", "name": n, "action": "press"}))
            await self.ws.send_str(json.dumps({"type": "btn", "name": n, "action": "release"}))
        await asyncio.sleep(0.3)

    async def leave(self):
        await self.ws.close(); await self.s.close(); await asyncio.sleep(0.8)


async def admin(s, **action):
    async with s.post(BASE + "api/admin", json=action, headers=API) as r:
        return await r.json()


async def main():
    async with aiohttp.ClientSession() as s:
        await admin(s, action="settings", autoplay=True, queue="manual", control="granted", entry="open")
        st = await (await s.get(BASE + "api/admin", headers=API)).json()
        for p in st["people"]:  # clean slate
            if p["role"] != "admin":
                await admin(s, action="kick", id=p["id"])

        before = await (await s.get(BASE + "api/users", headers=API)).json()
        b0 = next((u for u in before if u["name"] == "ТестПетя"), {})
        petya, vasya = Player("ТестПетя"), Player("ТестВася")
        print("1. Петя заходит, никто не играет → сразу управление")
        await petya.join()
        check(petya.me.get("can_control") is True, f"Петя играет (you={petya.me.get('can_control')})")

        print("2. Вася заходит, Петя играет → Вася в очереди")
        await vasya.join()
        check(not vasya.me.get("can_control") and vasya.me.get("queue_pos") == 1, f"Вася 1-й в очереди (pos={vasya.me.get('queue_pos')})")

        print("3. Петя жмёт кнопки")
        await petya.press("cross", "cross", "r2", "square")

        print("4. Админ отзывает доступ у Пети")
        await admin(s, action="revoke", id=petya.me["id"])
        await asyncio.sleep(0.5)
        check(petya.me.get("can_control") is False and petya.me.get("revoked") is True, "у Пети нет управления, revoked=True")
        check(vasya.me.get("can_control") is False, "в ручной очереди Вася сам не получил управление")

        print("5. Петя перезаходит — доступ не возвращается сам")
        await petya.leave(); await petya.join()
        check(petya.me.get("can_control") is False and petya.me.get("revoked") is True, "после перезахода Петя всё ещё только смотрит")

        print("6. Админ даёт поиграть Пете → доступ возвращён")
        await admin(s, action="grant", id=petya.me["id"])
        await asyncio.sleep(0.5)
        check(petya.me.get("can_control") is True and not petya.me.get("revoked"), "Петя снова играет, revoked снят")

        print("7. Петя уходит → в журнале 'played', в истории счётчики")
        await petya.press("triangle")
        await petya.leave()
        await vasya.leave()
        st = await (await s.get(BASE + "api/admin", headers=API)).json()
        played = [e for e in st["log"] if e["ev"] == "played" and e["name"] == "ТестПетя"]
        check(len(played) >= 1, "событие played: " + (played[-1]["detail"] if played else "нет"))
        users = await (await s.get(BASE + "api/users", headers=API)).json()
        u = next((u for u in users if u["name"] == "ТестПетя"), {})
        d_press = u.get("presses", 0) - b0.get("presses", 0)
        d_cross = u.get("buttons", {}).get("cross", 0) - b0.get("buttons", {}).get("cross", 0)
        check(d_press == 5 and d_cross == 2,
              f"история Пети за тест: +{d_press} нажатий, ✕ +{d_cross}; всего входов {u.get('logins')}, IP {list(u.get('ips', {}))}")

        await admin(s, action="settings", queue="auto")
    print("\nИТОГ:", "всё прошло" if OK else "ЕСТЬ ОШИБКИ")


asyncio.run(main())
