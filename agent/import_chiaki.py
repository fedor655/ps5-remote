"""Import the PS5 registration made by chiaki-ng (Windows registry) into a pyremoteplay-style JSON file."""
import json, sys, winreg
from pathlib import Path

KEY = r"Software\Chiaki\Chiaki\registered_hosts\1"

def qt_bytes(v):
    if isinstance(v, bytes):
        v = v.decode("utf-16-le")
    v = v.rstrip("\x00")
    assert v.startswith("@ByteArray(") and v.endswith(")"), v[:20]
    return v[len("@ByteArray("):-1].encode("latin-1")

def main(out):
    k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY)
    vals = {}
    i = 0
    while True:
        try:
            n, v, t = winreg.EnumValue(k, i)
        except OSError:
            break
        vals[n] = v
        i += 1
    regist = qt_bytes(vals["rp_regist_key"])
    rp_key = qt_bytes(vals["rp_key"])
    mac = qt_bytes(vals["server_mac"])
    print("regist len", len(regist), "printable:", regist.rstrip(b"\0").decode("ascii", "replace"))
    print("rp_key len", len(rp_key), "mac len", len(mac))
    data = {
        "host_id": mac.hex().upper(),
        "host_name": vals.get("server_nickname"),
        "host_type": "PS5" if str(vals.get("target")) == "1000100" else "PS4",
        "regist_key_raw": regist.hex(),
        "rp_key": rp_key.hex(),
    }
    Path(out).write_text(json.dumps(data, indent=2))
    print("saved", out, data["host_id"], data["host_type"])

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "agent/console.json")
