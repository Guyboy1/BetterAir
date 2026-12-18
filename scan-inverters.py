#!/usr/bin/env python3
"""
BetterAir solar-inverter scanner.

Detects the local /24 subnet and probes all 254 addresses with 60 parallel
workers. A device is only reported when it answers a brand-specific probe with
a verified solar-inverter signature — open ports alone never count.

    python3 scan-inverters.py           # human-readable list
    python3 scan-inverters.py --json    # machine-readable (used by /api/solar/scan)
    python3 scan-inverters.py --subnet 192.168.0

Supported signatures:
  Fronius      HTTP  /solar_api/v1/GetPowerFlowRealtimeData.fcgi (JSON Body.Data)
               or    /solar_api/GetAPIVersion.cgi ("BaseURL")
  Enphase      HTTPS/HTTP /api/v1/production ("wattsNow") or /info (envoy)
  Solplanet    HTTP  :8484 or :80 /getdevdata.cgi?device=2 (AISWEI CGI JSON)
  APsystems    HTTP  :8050 or :80 /getOutputData (EZ1 JSON)
  SMA          HTTP(S) /dyn/getDashValues.json (WebConnect JSON "result")
  SolarEdge    Modbus TCP :1502 / :502 (SunSpec "SunS")
  Sungrow      Modbus TCP :502 input reg 5016 (plausible U32 W)
  Huawei       Modbus TCP :502 holding reg 32064 (plausible I32 W)
  Victron      Modbus TCP :502 unit 100 (SunSpec "SunS")
  Deye/Solis/Sofar  Solarman logger status.html / web status, or Modbus SunSpec
  LuxPower/EG4 binary dongle on :8000 (0xA1 0x1A heartbeat or 0xA5A5 reply)
  Generic      any valid Modbus TCP response on :502/:1502 (protocol-verified)

Timeouts are generous (0.5–0.8 s) so slow Wi-Fi hosts and inverter web servers
with cold ARP caches are not missed — the scanner runs on the wall tablet.

No third-party dependencies — standard library only.
"""
import argparse
import concurrent.futures as cf
import json
import re
import socket
import ssl
import struct
import sys
import urllib.request

TIMEOUT = 0.8
WORKERS = 60
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


def local_subnet():
    # 1) UDP "connect" (no packets sent) — reveals the LAN source address
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ".".join(ip.split(".")[:3])
    except Exception:
        pass
    # 2) Linux/Android: local addresses from the kernel FIB table
    #    (an IP line followed by "/32 host LOCAL" is a local interface address)
    try:
        last_ip = None
        with open("/proc/net/fib_trie", "r") as fh:
            for line in fh:
                m = re.search(r"|--\s*(\d+\.\d+\.\d+\.\d+)\s*$", line)
                if m:
                    last_ip = m.group(1)
                elif "host LOCAL" in line and last_ip and not last_ip.startswith("127."):
                    return ".".join(last_ip.split(".")[:3])
    except Exception:
        pass
    # 3) hostname resolution (works on some macOS/Linux setups)
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127."):
                return ".".join(ip.split(".")[:3])
    except Exception:
        pass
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
        req = urllib.request.Request(url, headers={"User-Agent": "SolarScanner/1.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=_CTX) as r:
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


def modbus_answers(ip, port):
    """True when the host speaks Modbus TCP at all (valid protocol reply)."""
    try:
        with socket.create_connection((ip, port), timeout=TIMEOUT) as s:
            s.settimeout(TIMEOUT)
            s.sendall(b"\x00\x01\x00\x00\x00\x06\x01\x04\x00\x00\x00\x01")
            resp = s.recv(16)
            return len(resp) >= 8 and resp[:4] == b"\x00\x01\x00\x00"
    except Exception:
        return False


def sunspec(ip, port, unit=1):
    for base in (40000, 0):
        regs = modbus_regs(ip, port, unit, 3, base, 2)
        if regs and regs[0] == 0x5375 and regs[1] == 0x6E53:
            return True
    return False


PROBE_PORTS = (80, 443, 502, 1502, 8000, 8050, 8484)


def open_ports(ip):
    """TCP pre-filter. 0.5 s per port — generous enough for Wi-Fi ARP delays."""
    found = []
    for port in PROBE_PORTS:
        try:
            with socket.create_connection((ip, port), timeout=0.5):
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
    # Fronius — local Solar API JSON, else the API-version endpoint
    if has(80):
        d = http_json(f"http://{ip}/solar_api/v1/GetPowerFlowRealtimeData.fcgi")
        if isinstance(d, dict) and "Data" in (d.get("Body") or {}):
            add("fronius", 80, "Solar API GetPowerFlowRealtimeData")
            return hits
        if "baseurl" in http_text(f"http://{ip}/solar_api/GetAPIVersion.cgi"):
            add("fronius", 80, "Solar API GetAPIVersion")
            return hits
    # Enphase Envoy / IQ Gateway — local production API (HTTPS, then HTTP)
    for scheme, port in (("https", 443), ("http", 80)):
        if not has(port):
            continue
        d = http_json(f"{scheme}://{ip}/api/v1/production")
        if isinstance(d, dict) and "wattsNow" in d:
            add("enphase", port, "Envoy production API")
            return hits
        d = http_json(f"{scheme}://{ip}/info")
        if isinstance(d, dict) and "envoy" in json.dumps(d).lower():
            add("enphase", port, "Envoy device info")
            return hits
    # Solplanet / AISWEI CGI — :8484 or plain :80
    for port in (8484, 80):
        if not has(port):
            continue
        d = http_json(f"http://{ip}:{port}/getdevdata.cgi?device=2&sn=1")
        if isinstance(d, dict) and any(k in d for k in ("pac", "flg", "sn", "iam")):
            add("solplanet", port, "AISWEI getdevdata CGI")
            return hits
        if port == 80 and '"sn"' in http_text(f"http://{ip}/setting.cgi"):
            add("solplanet", 80, "AISWEI setting CGI")
            return hits
    # APsystems EZ1 microinverters — :8050 or :80
    for port in (8050, 80):
        if not has(port):
            continue
        txt = http_text(f"http://{ip}:{port}/getOutputData")
        if txt and ("e1" in txt or "power" in txt):
            try:
                d = json.loads(txt)
            except Exception:
                d = None
            if isinstance(d, dict):
                add("apsystems", port, "EZ1 getOutputData")
                return hits
    # SMA WebConnect — HTTP POST or HTTPS GET
    if has(80):
        d = http_json(f"http://{ip}/dyn/getDashValues.json", post=True)
        if isinstance(d, dict) and "result" in d:
            add("sma", 80, "WebConnect getDashValues")
            return hits
    if has(443) and "result" in http_text(f"https://{ip}/dyn/getDashValues.json"):
        add("sma", 443, "WebConnect getDashValues (HTTPS)")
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
    if has(80):
        txt = http_text(f"http://{ip}/status.html")
        if "webdata_sn" in txt:
            add("solarman", 80, "Solarman logger status.html (Deye/Solis/Sofar)")
            return hits
        txt = http_text(f"http://{ip}/")
        if "solarman" in txt or "igen-tech" in txt or ("lsw" in txt and "logger" in txt):
            add("solarman", 80, "Solarman logger web status (Deye/Solis/Sofar)")
            return hits
    if has(502) and sunspec(ip, 502, 1):
        add("sunspec", 502, "SunSpec Modbus (Deye/Solis/Sofar class)")
        return hits
    # LuxPower / EG4 — binary dongle on port 8000: heartbeat prefix or heartbeat reply
    if has(8000):
        try:
            with socket.create_connection((ip, 8000), timeout=TIMEOUT) as s:
                s.settimeout(TIMEOUT)
                try:
                    first = s.recv(16)
                except Exception:
                    first = b""
                if first.startswith(b"\xa1\x1a"):
                    add("luxpower", 8000, "Dongle heartbeat 0xA1 0x1A")
                    return hits
                s.sendall(bytes.fromhex("a5a50000000000000000000000000000"))
                reply = s.recv(64)
                if reply[:2] == b"\xa5\xa5":
                    add("luxpower", 8000, "Dongle heartbeat 0xA5A5")
                    return hits
        except Exception:
            pass
    # Generic Modbus TCP — protocol-verified answer, brand unknown
    for p in (502, 1502):
        if has(p) and modbus_answers(ip, p):
            add("modbus", p, f"Modbus TCP :{p} (Sungrow/SolarEdge/Huawei/Victron/SMA class)")
            return hits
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