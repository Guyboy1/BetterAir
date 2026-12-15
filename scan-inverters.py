#!/usr/bin/env python3
"""
BetterAir solar-inverter scanner.

Detects the local /24 subnet and probes all 254 addresses with 60 parallel
workers. A device is only reported when it answers a brand-specific probe with
a verified solar-inverter signature — open ports alone never count.

    python3 scan-inverters.py           # human-readable list
    python3 scan-inverters.py --json    # machine-readable (used by /api/solar/scan)

Supported signatures:
  Fronius      HTTP  /solar_api/v1/GetPowerFlowRealtimeData.fcgi  (JSON Body.Data)
  Enphase      HTTPS /api/v1/production or /info                  (envoy JSON)
  Solplanet    HTTP  :8484/getdevdata.cgi?device=2                (AISWEI CGI JSON)
  APsystems    HTTP  :8050/getOutputData                          (EZ1 JSON)
  SMA          HTTP  /dyn/getDashValues.json                      (WebConnect JSON)
  SolarEdge    Modbus TCP :1502 / :502                            (SunSpec "SunS")
  Sungrow      Modbus TCP :502 input reg 5016                     (plausible U32 W)
  Huawei       Modbus TCP :502 holding reg 32064                  (plausible I32 W)
  Victron      Modbus TCP :502 unit 100                           (SunSpec "SunS")
  Deye/Solis/Sofar  Solarman logger web status or Modbus SunSpec
  LuxPower/EG4 binary dongle heartbeat on :8000                   (0xA5A5 reply)

No third-party dependencies — standard library only.
"""
import argparse
import concurrent.futures as cf
import json
import socket
import ssl
import struct
import sys
import urllib.request

TIMEOUT = 0.45
WORKERS = 60
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


def local_subnet():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ".".join(ip.split(".")[:3])
    except Exception:
        return None


def http_json(url, timeout=TIMEOUT, post=False):
    try:
        req = urllib.request.Request(url, data=b"{}" if post else None,
                                     headers={"Content-Type": "application/json"} if post else {})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
            return json.loads(r.read(200000).decode("utf-8", "replace"))
    except Exception:
        return None


def http_text(url, timeout=TIMEOUT):
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=_CTX) as r:
            return r.read(100000).decode("utf-8", "replace").lower()
    except Exception:
        return ""


def modbus_regs(ip, port, unit, fc, addr, count, timeout=TIMEOUT):
    try:
        with socket.create_connection((ip, port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(struct.pack(">HHHBBHH", 1, 0, 6, unit, fc, addr, count))
            head = s.recv(8)
            if len(head) < 8:
                return None
            _, _, length, _, r_fc = struct.unpack(">HHHBB", head)
            if r_fc & 0x80:
                return None
            body = b""
            while len(body) < length - 2:
                chunk = s.recv(length - 2 - len(body))
                if not chunk:
                    return None
                body += chunk
            n = body[0]
            return list(struct.unpack(">" + "H" * (n // 2), body[1:1 + n]))
    except Exception:
        return None


def sunspec(ip, port, unit=1):
    for base in (40000, 0):
        regs = modbus_regs(ip, port, unit, 3, base, 2)
        if regs and regs[0] == 0x5375 and regs[1] == 0x6E53:
            return True
    return False


PROBE_PORTS = (80, 443, 502, 1502, 8000, 8050, 8484)


def open_ports(ip):
    """Fast TCP pre-filter: only hosts with a listening port get brand probes.
    Keeps a full /24 sweep in the ~2-second range on a quiet LAN."""
    found = []
    for port in PROBE_PORTS:
        try:
            with socket.create_connection((ip, port), timeout=0.2):
                found.append(port)
        except Exception:
            pass
    return found


def probe(ip):
    hits = []
    ports = open_ports(ip)
    if not ports:
        return hits

    def add(brand, port, evidence):
        hits.append({"ip": ip, "brand": brand, "port": port, "evidence": evidence})

    has = lambda p: p in ports
    # Fronius — local Solar API JSON
    d = http_json(f"http://{ip}/solar_api/v1/GetPowerFlowRealtimeData.fcgi") if has(80) else None
    if isinstance(d, dict) and "Data" in (d.get("Body") or {}):
        add("fronius", 80, "Solar API GetPowerFlowRealtimeData")
        return hits
    # Enphase Envoy / IQ Gateway — local HTTPS production API
    d = http_json(f"https://{ip}/api/v1/production") if has(443) else None
    if isinstance(d, dict) and "wattsNow" in d:
        add("enphase", 443, "Envoy production API")
        return hits
    d = http_json(f"https://{ip}/info") if has(443) else None
    if isinstance(d, dict) and "envoy" in json.dumps(d).lower():
        add("enphase", 443, "Envoy device info")
        return hits
    # Solplanet / AISWEI CGI
    d = http_json(f"http://{ip}:8484/getdevdata.cgi?device=2") if has(8484) else None
    if isinstance(d, dict) and any(k in d for k in ("pac", "flg", "sn", "iam")):
        add("solplanet", 8484, "AISWEI getdevdata CGI")
        return hits
    # APsystems EZ1 microinverters
    d = http_json(f"http://{ip}:8050/getOutputData") if has(8050) else None
    if isinstance(d, dict) and ("power" in json.dumps(d).lower() or "body" in d):
        add("apsystems", 8050, "EZ1 getOutputData")
        return hits
    # SMA WebConnect
    d = http_json(f"http://{ip}/dyn/getDashValues.json", post=True) if has(80) else None
    if isinstance(d, dict) and "result" in d:
        add("sma", 80, "WebConnect getDashValues")
        return hits
    # SolarEdge — SunSpec on 1502 (preferred) or 502
    for p in (1502, 502):
        if has(p) and sunspec(ip, p, 1):
            add("solaredge", p, "SunSpec Modbus marker")
            return hits
    # Victron — Venus SunSpec on unit 100
    if has(502) and sunspec(ip, 502, 100):
        add("victron", 502, "Venus SunSpec unit 100")
        return hits
    # Sungrow — input register 5016 (total active power, U32 watts)
    regs = modbus_regs(ip, 502, 1, 4, 5016, 2) if has(502) else None
    if regs and len(regs) == 2:
        w = (regs[0] << 16) | regs[1]
        if 0 <= w < 100000:
            add("sungrow", 502, f"Modbus input 5016 = {w} W")
            return hits
    # Huawei SUN2000 — holding 32064 (active power, I32 watts)
    regs = modbus_regs(ip, 502, 1, 3, 32064, 2) if has(502) else None
    if regs and len(regs) == 2:
        w = (regs[0] << 16) | regs[1]
        if w >= 0x80000000:
            w -= 0x100000000
        if -100000 < w < 100000:
            add("huawei", 502, f"Modbus holding 32064 = {w} W")
            return hits
    # Deye / Solis / Sofar — Solarman logger web status, else generic SunSpec
    txt = http_text(f"http://{ip}/") if has(80) else ""
    if "solarman" in txt or "igen-tech" in txt or "lsw" in txt and "logger" in txt:
        add("solarman", 80, "Solarman logger web status (Deye/Solis/Sofar)")
        return hits
    if has(502) and sunspec(ip, 502, 1):
        add("sunspec", 502, "SunSpec Modbus (Deye/Solis/Sofar class)")
        return hits
    # LuxPower / EG4 — binary dongle heartbeat on port 8000
    try:
        if not has(8000):
            return hits
        with socket.create_connection((ip, 8000), timeout=TIMEOUT) as s:
            s.settimeout(TIMEOUT)
            s.sendall(bytes.fromhex("a5a50000000000000000000000000000"))
            reply = s.recv(64)
            if reply[:2] == b"\xa5\xa5":
                add("luxpower", 8000, "Dongle heartbeat 0xA5A5")
    except Exception:
        pass
    return hits


def main():
    ap = argparse.ArgumentParser(description="Scan the local network for solar inverters")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--subnet", help="override the /24 prefix, e.g. 192.168.0")
    args = ap.parse_args()
    prefix = args.subnet or local_subnet()
    if not prefix:
        out = {"ok": False, "error": "Could not determine the local subnet"}
        print(json.dumps(out) if args.json else out["error"])
        return
    ips = [f"{prefix}.{i}" for i in range(1, 255)]
    found = []
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for hits in ex.map(probe, ips):
            found.extend(hits)
    if args.json:
        print(json.dumps({"ok": True, "subnet": prefix + ".0/24", "found": found}))
    else:
        print(f"Scanned {prefix}.0/24 ({len(ips)} addresses, {WORKERS} workers)")
        if not found:
            print("No verified solar inverters found.")
        for h in found:
            print(f"  {h['ip']:<15} {h['brand']:<10} port {h['port']:<5} {h['evidence']}")


if __name__ == "__main__":
    main()