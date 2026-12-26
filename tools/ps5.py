"""PS5 Remote — command line control (for scripts and for Claude).

    python tools/ps5.py status
    python tools/ps5.py shot [file.jpg]             # snapshot of the console screen
    python tools/ps5.py press cross [circle ...]    # tap buttons in order
    python tools/ps5.py hold r2 1.5                 # hold a button for N seconds
    python tools/ps5.py stick left 0 -1 0.8         # push a stick (x y) for N seconds
    python tools/ps5.py seq "right right cross"     # taps with a short pause between
    python tools/ps5.py wake | standby | off

Admin (same as the 👑 panel on the site):
    python tools/ps5.py people                      # who is on the site, queue, settings
    python tools/ps5.py grant <name>                # give control to a person (by name)
    python tools/ps5.py revoke [name]               # take control away and keep it away (watch only)
    python tools/ps5.py restore <name>              # lift a revoke
    python tools/ps5.py users                       # everyone who ever came: IPs (country/ISP), play time, buttons
    python tools/ps5.py autoplay on|off             # newcomers get control right away (or queue) / only on request
    python tools/ps5.py record on|off               # record every stream to video on the home PC
    python tools/ps5.py kick <name> | ban <name>    # kick / kick + ban IP for 1 hour
    python tools/ps5.py queue auto|manual           # play queue hands control over automatically or not
    python tools/ps5.py control granted|all         # one player at a time, or everyone can press buttons
    python tools/ps5.py entry open|approval         # password is enough, or admin approves each newcomer
    python tools/ps5.py idle 0|3|5|10|20            # minutes without input before control is taken away
    python tools/ps5.py log [N]                     # last N events

Reads base URL + API token from tools/token.json (or PS5_BASE / PS5_TOKEN env vars).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONF = json.loads((HERE / "token.json").read_text()) if (HERE / "token.json").exists() else {}
BASE = os.environ.get("PS5_BASE", CONF.get("base", "")).rstrip("/") + "/"
TOKEN = os.environ.get("PS5_TOKEN", CONF.get("api_token", ""))


def call(path: str, body: dict | None = None, timeout: float = 60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method="POST" if data is not None else "GET",
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.headers.get("Content-Type", "")


def inp(seq):
    out, _ = call("api/input", {"seq": seq})
    print(out.decode())


def admin_state() -> dict:
    return json.loads(call("api/admin")[0])


def admin(action: dict) -> dict:
    return json.loads(call("api/admin", action)[0])


def print_people(st: dict):
    s = st["settings"]
    print(f"settings: entry={s.get('entry')} control={s.get('control')} queue={s.get('queue')} idle_min={s.get('idle_min')}"
          f" autoplay={s.get('autoplay')} record={s.get('record')}")
    r = st.get("recording") or {}
    if r:
        print(f"recording: {'ON → ' + r.get('file', '') if r.get('on') else 'not now'}  dir={r.get('dir', '')}  used={r.get('used_gb')} GB")
    if not st["people"]:
        print("  (на сайте никого)")
    for p in st["people"]:
        tags = [p["role"]]
        if p["playing"] and p["role"] != "admin":
            tags.append("ИГРАЕТ")
        if p["queue_pos"]:
            tags.append(f"{p['queue_pos']}-й в очереди")
        if not p["approved"]:
            tags.append("ждёт одобрения")
        if p.get("revoked"):
            tags.append("доступ отозван")
        geo = f" ({p['geo']})" if p.get("geo") else ""
        r = p.get("rtc") or {}
        via = f"webrtc rtt={r.get('rtt')}ms loss={r.get('loss')}%" if p.get("via") == "webrtc" else f"ws lag={p['lag']}ms"
        print(f"  {p['name']:<16} [{', '.join(tags)}] {p['device']} {p['ip']}{geo} {via} idle={p['idle']}s")


def find_person(st: dict, name: str) -> dict | None:
    name = name.lower()
    exact = [p for p in st["people"] if p["name"].lower() == name]
    part = [p for p in st["people"] if name in p["name"].lower()]
    found = exact or part
    if len(found) > 1:
        print("несколько совпадений:", ", ".join(p["name"] for p in found))
        return None
    return found[0] if found else None


def main(argv):
    if not argv:
        print(__doc__); return
    cmd, args = argv[0], argv[1:]
    if cmd == "status":
        print(call("api/status")[0].decode())
    elif cmd == "shot":
        target = Path(args[0]) if args else HERE / "shot.jpg"
        try:
            data, ctype = call("api/snapshot.jpg?q=85", timeout=60)
        except urllib.error.HTTPError as e:
            print("no frame:", e.read().decode()); return
        target.write_bytes(data)
        print(target)
    elif cmd == "press":
        seq = []
        for b in args:
            seq += [{"type": "btn", "name": b, "action": "tap"}, {"wait": 0.35}]
        inp(seq)
    elif cmd == "seq":
        seq = []
        for b in " ".join(args).split():
            if b.replace(".", "", 1).isdigit():
                seq.append({"wait": float(b)})
            else:
                seq += [{"type": "btn", "name": b, "action": "tap"}, {"wait": 0.35}]
        inp(seq)
    elif cmd == "hold":
        b, sec = args[0], float(args[1]) if len(args) > 1 else 1.0
        inp([{"type": "btn", "name": b, "action": "press"}, {"wait": sec}, {"type": "btn", "name": b, "action": "release"}])
    elif cmd == "stick":
        st, x, y = args[0], float(args[1]), float(args[2])
        sec = float(args[3]) if len(args) > 3 else 0.5
        inp([{"type": "stick", "stick": st, "x": x, "y": y}, {"wait": sec}, {"type": "stick", "stick": st, "x": 0, "y": 0}])
    elif cmd in ("wake", "standby"):
        print(call(f"api/power/{'on' if cmd == 'wake' else 'standby'}", {})[0].decode())
    elif cmd == "off":
        print(call("api/power/stream-off", {})[0].decode())
    elif cmd == "people":
        print_people(admin_state())
    elif cmd in ("grant", "kick", "ban"):
        if not args:
            print(f"usage: {cmd} <name>"); return
        p = find_person(admin_state(), " ".join(args))
        if not p:
            print("на сайте нет такого человека — он должен быть онлайн (см. `people`)"); return
        print_people(admin({"action": cmd, "id": p["id"]}))
    elif cmd in ("revoke", "restore"):
        if args:
            p = find_person(admin_state(), " ".join(args))
            if not p:
                print("на сайте нет такого человека (см. `people`)"); return
            print_people(admin({"action": cmd, "id": p["id"]}))
        elif cmd == "revoke":
            print_people(admin({"action": "revoke"}))
        else:
            print("usage: restore <name>")
    elif cmd in ("queue", "control", "entry", "idle", "autoplay", "record"):
        key = "idle_min" if cmd == "idle" else cmd
        val = int(args[0]) if cmd == "idle" else (args[0] == "on") if cmd in ("autoplay", "record") else args[0]
        print_people(admin({"action": "settings", key: val}))
    elif cmd == "users":
        for u in json.loads(call("api/users")[0]):
            ips = ", ".join(f"{ip} ({r.get('geo') or '?'})" for ip, r in list(u.get("ips", {}).items())[:4])
            top = ", ".join(f"{b} {n}" for b, n in sorted(u.get("buttons", {}).items(), key=lambda kv: -kv[1])[:5])
            print(f"{u['name']:<16} last {u.get('last', '')}  logins {u.get('logins', 0)}  played {u.get('play_sec', 0) // 60} min"
                  f"  presses {u.get('presses', 0)}{' (' + top + ')' if top else ''}\n{'':<16} {ips}  {', '.join(u.get('devices', []))}")
    elif cmd == "log":
        n = int(args[0]) if args else 20
        for e in admin_state()["log"][-n:]:
            print(f"{e['t']}  {e['ev']:<15} {e['name']:<14} {e['detail']}  {e['ip']}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
