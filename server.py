#!/usr/bin/env python3
"""
BetterAir — a premium local-first replacement UI for Advantage Air MyPlace/MyAir.

Single-file FastAPI backend. The tablet runs this; phones just open the website.

    python3 server.py            # normal: auto-discovers the Advantage Air controller
    python3 server.py --demo     # demo: simulates a system from myplace.json (no hardware)
    python3 server.py --port 80  # serve on port 80 so http://<tablet-ip>/ just works

Runtime data lives in ./data (config, presets, automations, ui prefs, temp logs).
Requires: fastapi, uvicorn, httpx, websockets  (pip install -r requirements.txt)
Python 3.9+
"""
import argparse
import asyncio
import csv
import hashlib
import io
import json
import math
import os
import random
import socket
import struct
import subprocess
import sys
import time
import uuid
from collections import deque
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import JSONResponse, FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
LOGS = DATA / "logs"
STATIC = BASE / "static"
DATA.mkdir(exist_ok=True)
LOGS.mkdir(exist_ok=True)

POLL_INTERVAL = 4.0          # seconds between getSystemData polls
LOG_INTERVAL = 60.0          # seconds between temperature snapshots
AUTOMATION_TICK = 4.0        # automation evaluation cadence
DEVICE_PORT = 2025

app = FastAPI(title="BetterAir")

# ---------------------------------------------------------------------------
# Small JSON store helpers
# ---------------------------------------------------------------------------

def load_json(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


CONFIG_F = DATA / "config.json"
PRESETS_F = DATA / "presets.json"
AUTOMATIONS_F = DATA / "automations.json"
UI_F = DATA / "ui_prefs.json"
AUTOLOG_F = DATA / "automation_log.json"
ROOMTIMERS_F = DATA / "room_timers.json"

config: Dict[str, Any] = load_json(CONFIG_F, {})
if "device_ip" not in config:
    config["device_ip"] = ""   # empty = auto-discover (localhost, then local network scan)
    save_json(CONFIG_F, config)
config.setdefault("homeName", "MyHome")
config.setdefault("model", "myair5_medium")
config.setdefault("rate", 0.30)          # $ per kWh, editable in Insights
config.setdefault("budgetDaily", 0)      # $ per day, 0 = disabled
config.setdefault("budgetAction", "escalate")  # warn | low | escalate
config.setdefault("autoUpdate", True)    # nightly git update check (Settings toggle)
config.setdefault("tariffMode", "flat")  # flat | tou
config.setdefault("tou", {
    "peak": 0.45, "shoulder": 0.30, "offpeak": 0.18, "supply": 0.0,
    # windows: {days:[0=Mon..6=Sun], from:"HH:MM", to:"HH:MM", period:"peak|shoulder|offpeak"}
    "windows": [
        {"days": [0, 1, 2, 3, 4], "from": "07:00", "to": "09:00", "period": "peak"},
        {"days": [0, 1, 2, 3, 4], "from": "17:00", "to": "21:00", "period": "peak"},
        {"days": [0, 1, 2, 3, 4, 5, 6], "from": "22:00", "to": "06:00", "period": "offpeak"},
    ],
    "plan": None,
})
config.setdefault("solar", {"enabled": False, "brand": "fronius", "ip": "", "port": 0,
                            "pollSec": 10, "wsUrl": "", "jsonPath": "", "sn": ""})
config.setdefault("roomBudgets", {})     # zid -> {daily: $, warn: %}
config.setdefault("pinBudget", "")       # sha256 of general-budget PIN ("" = none)
config.setdefault("pinRooms", "")        # sha256 of room-budget PIN ("" = none)
if "lat" not in config or "lon" not in config:
    config.setdefault("lat", -27.4698)   # Brisbane default
    config.setdefault("lon", 153.0251)
    config.setdefault("locSource", "default")
save_json(CONFIG_F, config)
presets: Dict[str, Any] = load_json(PRESETS_F, {"presets": {}})
automations: Dict[str, Any] = load_json(AUTOMATIONS_F, {"automations": {}})
ui_prefs: Dict[str, Any] = load_json(UI_F, {"zones": {}, "theme": "auto"})
automation_log: List[Dict[str, Any]] = load_json(AUTOLOG_F, [])
TRASH_F = DATA / "trash.json"
ACTIVITY_F = DATA / "activity.json"
REPORTS_F = DATA / "reports.json"
RBS_F = DATA / "room_budget_state.json"
PRECOOL_F = DATA / "precool.json"
trash: Dict[str, Any] = load_json(TRASH_F, {"presets": {}, "automations": {}})
activity: List[Dict[str, Any]] = load_json(ACTIVITY_F, [])
reports: Dict[str, Any] = load_json(REPORTS_F, {})
room_budget_state: Dict[str, Any] = load_json(RBS_F, {})
precool_state: Dict[str, Any] = load_json(PRECOOL_F, {"jobs": {}, "scenes": {}})
MAX_ITEMS = 50                            # scenes / automations hard limit
# Per-room countdown timers run here in the backend (the controller only has a
# system-wide countDownToOff). Each entry: {"until": epoch, "minutes": original}.
room_timers: Dict[str, Any] = load_json(ROOMTIMERS_F, {})

# ---------------------------------------------------------------------------
# Global runtime state
# ---------------------------------------------------------------------------

class Runtime:
    def __init__(self) -> None:
        self.state: Dict[str, Any] = {}          # last getSystemData payload
        self.connected: bool = False
        self.demo: bool = False
        self.device_ip: Optional[str] = config.get("device_ip")
        self.last_poll: float = 0.0
        self.last_watchdog: float = 0.0   # cooldown for polling re-init (no 15s log flood)
        self.last_error: str = ""
        self.fail_count: int = 0
        self.discovering: bool = False
        self.clients: List[WebSocket] = []
        self.prev_flat: Dict[str, Any] = {}      # flattened state for change triggers
        self.cond_latched: Dict[str, bool] = {}  # automation edge detection
        self.last_fired: Dict[str, float] = {}
        self.last_log: float = 0.0

        self.budget_stage: int = 0
        self.budget_day: str = ""
        self.solar: Dict[str, Any] = {"w": 0.0, "ok": False, "ts": 0.0, "error": ""}
        self.temp_hist: Dict[str, deque] = {}    # zone -> recent (t, temp) for window detection
        self.window_cooldown: Dict[str, float] = {}
        self.budget_info: Dict[str, Any] = {}    # general + per-room budget snapshot for clients
        self.tasks: Dict[str, Any] = {}          # named background tasks (watchdog)
        self.ws_names: Dict[int, str] = {}       # id(ws) -> device name
        self.had_clients: bool = False
        self.cool_cache: Dict[str, Any] = {"t": 0.0, "data": None}
        self.pin_challenges: Dict[str, Dict[str, Any]] = {}
        self.plan_cache: Dict[str, Any] = {}     # AER plan list cache
        self.report_notified: str = ""


RT = Runtime()


def now() -> float:
    return time.time()


def flatten_state(state: Dict[str, Any]) -> Dict[str, Any]:
    """ac1.info.setTemp -> value, ac1.zones.z01.measuredTemp -> value ..."""
    out: Dict[str, Any] = {}
    for ac_id, ac in (state.get("aircons") or {}).items():
        for k, v in (ac.get("info") or {}).items():
            out[f"{ac_id}.info.{k}"] = v
        for z_id, z in (ac.get("zones") or {}).items():
            for k, v in z.items():
                out[f"{ac_id}.zones.{z_id}.{k}"] = v
    return out


def deep_merge(dst: Dict[str, Any], src: Dict[str, Any]) -> Dict[str, Any]:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v
    return dst


async def broadcast(msg: Dict[str, Any]) -> None:
    if not RT.clients:
        return
    text = json.dumps(msg, ensure_ascii=False)
    dead = []
    for ws in RT.clients:
        try:
            await ws.send_text(text)
        except Exception:
            dead.append(ws)
    for ws in dead:
        if ws in RT.clients:
            RT.clients.remove(ws)


def public_state() -> Dict[str, Any]:
    return {
        "connected": RT.connected,
        "demo": RT.demo,
        "deviceIp": RT.device_ip,
        "discovering": RT.discovering,
        "lastPoll": RT.last_poll,
        "lastError": RT.last_error,
        "data": RT.state,
        "serverTime": now(),
        "build": int((STATIC / "index.html").stat().st_mtime),
        "sun": sun_times(),
        "roomTimers": {
            z: {"minutes": tm.get("minutes", 0), "until": tm.get("until", 0),
                "remaining": max(0.0, tm.get("until", 0) - now())}
            for z, tm in room_timers.items()
        },
        "solar": {"w": round(solar_w()), "ok": RT.solar.get("ok", False),
                  "enabled": bool((config.get("solar") or {}).get("enabled"))},
        "budgetInfo": RT.budget_info,
        "clients": len(RT.clients),
    }


async def push_state() -> None:
    await broadcast({"type": "state", "payload": public_state()})

# ---------------------------------------------------------------------------
# Device discovery
# ---------------------------------------------------------------------------

def local_ip() -> Optional[str]:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


async def probe(ip: str, client: httpx.AsyncClient) -> bool:
    """Verify an Advantage Air controller at ip:2025 via /getSystemData."""
    try:
        r = await client.get(f"http://{ip}:{DEVICE_PORT}/getSystemData", timeout=2.5)
        if r.status_code != 200:
            return False
        data = r.json()
        sys_type = str((data.get("system") or {}).get("sysType", ""))
        if "aircons" in data and ("MyAir" in sys_type or "MyPlace" in sys_type or "Aircon" in sys_type or data.get("aircons")):
            RT.state = data
            return True
    except Exception:
        pass
    return False


async def port_open(ip: str, sem: asyncio.Semaphore) -> Optional[str]:
    async with sem:
        try:
            fut = asyncio.open_connection(ip, DEVICE_PORT)
            _, writer = await asyncio.wait_for(fut, timeout=0.6)
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            return ip
        except Exception:
            return None


async def discover() -> Optional[str]:
    """Try saved IP, then localhost, then scan the local /24 for port 2025."""
    RT.discovering = True
    await push_state()
    try:
        async with httpx.AsyncClient() as client:
            candidates = []
            if RT.device_ip:
                candidates.append(RT.device_ip)
            candidates.append("127.0.0.1")
            for ip in candidates:
                if await probe(ip, client):
                    return ip
            lip = local_ip()
            if not lip:
                return None
            prefix = ".".join(lip.split(".")[:3])
            sem = asyncio.Semaphore(64)
            tasks = [port_open(f"{prefix}.{i}", sem) for i in range(1, 255)]
            hits = [ip for ip in await asyncio.gather(*tasks) if ip]
            for ip in hits:
                if await probe(ip, client):
                    return ip
        return None
    finally:
        RT.discovering = False


async def ensure_connection() -> None:
    ip = await discover()
    if ip:
        RT.device_ip = ip
        RT.connected = True
        RT.fail_count = 0
        RT.last_poll = now()
        RT.last_error = ""
        config["device_ip"] = ip
        save_json(CONFIG_F, config)
    else:
        RT.connected = False
        RT.last_error = "No Advantage Air controller found on the network"
    await push_state()

# ---------------------------------------------------------------------------
# Demo simulator (no hardware needed — seeds from myplace.json)
# ---------------------------------------------------------------------------

class Demo:
    def __init__(self) -> None:
        seed = load_json(BASE / "myplace.json", {})
        self.state = seed if seed.get("aircons") else {"aircons": {}, "system": {"sysType": "MyAir5", "name": "Demo"}}
        self.last_tick = now()

    def tick(self) -> Dict[str, Any]:
        t = now()
        dt = min(t - self.last_tick, 30.0)
        self.last_tick = t
        for ac in self.state.get("aircons", {}).values():
            info = ac.get("info", {})
            on = info.get("state") == "on"
            mode = info.get("mode", "cool")
            target = float(info.get("setTemp", 24))
            # countdown timers
            for key in ("countDownToOff", "countDownToOn"):
                v = info.get(key, 0)
                if v and v > 0:
                    info[key] = max(0, v - dt / 60.0)
                    if info[key] <= 0.01:
                        info[key] = 0
                        info["state"] = "off" if key == "countDownToOff" else "on"
            open_zones = [z for z in ac.get("zones", {}).values() if z.get("state") == "open"]
            for z in ac.get("zones", {}).values():
                if z.get("type", 0) == 0:
                    continue  # no sensor
                temp = float(z.get("measuredTemp", 25) or 25)
                ztarget = float(z.get("setTemp", target))
                if on and z.get("state") == "open" and mode in ("cool", "heat", "auto"):
                    eff_mode = mode
                    if mode == "auto":
                        eff_mode = "cool" if temp > ztarget else "heat"
                    goal = ztarget if eff_mode == "cool" else ztarget
                    # per-zone strength + fan factor so logged cool rates vary
                    fan_f = {"low": 0.72, "medium": 1.0, "high": 1.3, "autoAA": 1.0}.get(info.get("fan", "medium"), 1.0)
                    rate = (0.006 + 0.003 * (z.get("number", 1) % 3)) * fan_f * (1.0 if open_zones else 0.35)
                    delta = (goal - temp)
                    step = max(-rate * dt, min(rate * dt, delta))
                    if eff_mode == "cool":
                        step = min(step, 0) if delta < 0 else 0.002 * dt
                    else:
                        step = max(step, 0) if delta > 0 else -0.002 * dt
                    temp += step
                else:
                    # drift toward ambient 27.5
                    temp += (27.5 - temp) * 0.0006 * dt
                temp += math.sin(t / 37.0 + z.get("number", 0)) * 0.004
                z["measuredTemp"] = round(temp, 1)
        return self.state

    def apply(self, payload: Dict[str, Any]) -> None:
        # setAircon payloads are {"ac1": {...}}; local state wraps them in "aircons"
        deep_merge(self.state, {"aircons": payload})


DEMO: Optional[Demo] = None


def seed_demo_history() -> None:
    """Generate ~24h of plausible per-minute temperature history for demo mode,
    so Insights / analytics / trends are immediately meaningful."""
    import random
    rng = random.Random(42)
    ac = (DEMO.state.get("aircons") or {}).get("ac1")
    if not ac:
        return
    zone_ids = [z for z in (ac.get("zones") or {}) if ac["zones"][z].get("type", 0) != 0]
    if not zone_ids:
        return
    base = {z: float(ac["zones"][z].get("measuredTemp") or 26) or 26 for z in zone_ids}
    # per-zone cooling strength (°C/min at medium fan) — varied so Insights and
    # the reach scheduler have meaningful, distinct rates to work with
    strength = {z: 0.09 + 0.05 * ((i * 7) % 5) / 4.0 for i, z in enumerate(zone_ids)}
    temp = dict(base)
    end = int(now())
    start = end - 24 * 3600
    # group rows by date so they land in the right daily file
    by_day: Dict[str, List[str]] = {}
    for t in range(start, end, 60):
        dt = datetime.fromtimestamp(t)
        hour = dt.hour + dt.minute / 60.0
        # daily swing: warmest ~15:00, coolest ~05:00
        ambient = 26.0 + 2.6 * math.sin((hour - 9) / 24 * 2 * math.pi)
        # AC cycles during the hot part of the day (3 sessions → enough data);
        # fan varies by session so per-fan rates exist
        ac_on = (11 <= hour < 14) or (16 <= hour < 19) or (20 <= hour <= 23)
        fan = "high" if 12 <= hour < 15 else "low" if 20 <= hour <= 23 else "medium"
        fan_f = {"low": 0.72, "medium": 1.0, "high": 1.3}[fan]
        row_zones = {}
        for z in zone_ids:
            # historical demo: every sensor room was conditioned during the on
            # periods, so each accumulates its own cool-down data
            zopen = ac_on
            set_t = float(ac["zones"][z].get("setTemp", 24) or 24)
            if ac_on and zopen:
                if temp[z] > set_t:
                    # genuine cool-down ramp toward the target
                    temp[z] = max(set_t, temp[z] - strength[z] * fan_f + rng.uniform(-0.02, 0.02))
                else:
                    temp[z] = set_t + rng.uniform(-0.05, 0.05)   # hold at target
            else:
                temp[z] += (ambient - temp[z]) * 0.02 + rng.uniform(-0.03, 0.03)
            row_zones[z] = {"m": round(temp[z], 1), "s": set_t, "open": 1 if zopen else 0}
        snap = {"t": t, "ac": {"ac1": {
            "state": "on" if ac_on else "off", "mode": "cool", "fan": fan,
            "set": 24, "zones": row_zones}}}
        day = dt.date().isoformat()
        by_day.setdefault(day, []).append(json.dumps(snap, ensure_ascii=False))
    for day, lines in by_day.items():
        f = LOGS / f"temps-{day}.jsonl"
        if f.exists():
            continue
        with open(f, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

# ---------------------------------------------------------------------------
# Polling + setAircon
# ---------------------------------------------------------------------------

async def send_to_device(payload: Dict[str, Any]) -> bool:
    if RT.demo:
        DEMO.apply(payload)
        return True
    if not RT.device_ip:
        return False
    try:
        encoded = quote(json.dumps(payload, separators=(",", ":")))
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"http://{RT.device_ip}:{DEVICE_PORT}/setAircon?json={encoded}", timeout=4.0
            )
            ok = r.status_code == 200
            if ok:
                try:
                    body = r.json()
                    ok = body.get("ack", True) is not False
                except Exception:
                    pass
            return ok
    except Exception as e:
        RT.last_error = str(e)
        return False


def apply_optimistic(payload: Dict[str, Any]) -> None:
    """Merge change into cached state for instant UI feedback ONLY.
    The very next controller poll (~4s) overwrites everything — MyPlace is
    always the source of truth. No optimistic value is ever held against
    the controller's report (the old 8s freeze caused state fights)."""
    if RT.state:
        deep_merge(RT.state, {"aircons": payload})


async def poll_loop() -> None:
    while True:
        try:
            if RT.demo:
                RT.state = DEMO.tick()
                RT.connected = True
                RT.last_poll = now()
            elif RT.connected and RT.device_ip:
                try:
                    async with httpx.AsyncClient() as client:
                        r = await client.get(
                            f"http://{RT.device_ip}:{DEVICE_PORT}/getSystemData", timeout=3.5
                        )
                        data = r.json()
                    RT.state = data   # controller report always wins (MyPlace is truth)
                    RT.last_poll = now()
                    RT.fail_count = 0
                    RT.last_error = ""
                except Exception as e:
                    RT.fail_count += 1
                    RT.last_error = str(e)
                    if RT.fail_count >= 3:
                        RT.connected = False
                        asyncio.create_task(ensure_connection())
            else:
                if not RT.discovering:
                    asyncio.create_task(ensure_connection())
            if RT.state:
                # while disconnected the snapshot is stale: don't log phantom
                # runtime/cost or expire room timers against it (timers fire
                # once the controller is reachable again)
                if RT.connected:
                    await check_room_timers()
                    await check_open_windows()
                await push_state()
                if RT.connected:
                    await maybe_log()
        except Exception as e:
            RT.last_error = str(e)
        await asyncio.sleep(POLL_INTERVAL)

# ---------------------------------------------------------------------------
# Sunrise / sunset (NOAA solar position algorithm, no external deps)
# ---------------------------------------------------------------------------

def sun_times() -> Dict[str, Optional[float]]:
    lat = config.get("lat")
    lon = config.get("lon")
    if lat is None or lon is None:
        return {"sunrise": None, "sunset": None}
    try:
        lat, lon = float(lat), float(lon)
        today = date.today()
        n = today.toordinal() - date(2000, 1, 1).toordinal() + 0.5
        results = {}
        for event in ("sunrise", "sunset"):
            lng_hour = lon / 15.0
            t = n + ((6 if event == "sunrise" else 18) - lng_hour) / 24.0
            M = (0.9856 * t) - 3.289
            L = M + (1.916 * math.sin(math.radians(M))) + (0.020 * math.sin(math.radians(2 * M))) + 282.634
            L %= 360
            RA = math.degrees(math.atan(0.91764 * math.tan(math.radians(L)))) % 360
            RA = RA + ((L // 90) * 90 - (RA // 90) * 90)
            RA /= 15.0
            sinDec = 0.39782 * math.sin(math.radians(L))
            cosDec = math.cos(math.asin(sinDec))
            zenith = 90.833
            cosH = (math.cos(math.radians(zenith)) - sinDec * math.sin(math.radians(lat))) / (cosDec * math.cos(math.radians(lat)))
            if cosH > 1 or cosH < -1:
                results[event] = None
                continue
            H = (360 - math.degrees(math.acos(cosH))) if event == "sunrise" else math.degrees(math.acos(cosH))
            H /= 15.0
            T = H + RA - (0.06571 * t) - 6.622
            UT = (T - lng_hour) % 24
            tz_h = (datetime.now() - datetime.utcnow()).total_seconds() / 3600.0
            local_h = (UT + tz_h) % 24   # wrap into the local calendar day
            local = datetime.combine(today, datetime.min.time()) + timedelta(hours=local_h)
            results[event] = local.timestamp()
        return results
    except Exception:
        return {"sunrise": None, "sunset": None}

# ---------------------------------------------------------------------------
# Time-of-use tariffs
# ---------------------------------------------------------------------------

def _hhmm(s: str) -> int:
    try:
        h, m = str(s).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return 0


def rate_at(ts: float) -> tuple:
    """($/kWh, period) effective at a timestamp. Flat mode returns the single rate."""
    if config.get("tariffMode", "flat") != "tou":
        return float(config.get("rate", RATE) or RATE), "flat"
    tou = config.get("tou") or {}
    d = datetime.fromtimestamp(ts)
    mins = d.hour * 60 + d.minute
    dow = d.weekday()
    period = "shoulder"
    for w in tou.get("windows") or []:
        if dow not in (w.get("days") or [0, 1, 2, 3, 4, 5, 6]):
            continue
        a, b = _hhmm(w.get("from", "00:00")), _hhmm(w.get("to", "23:59"))
        inside = (a <= mins < b) if a <= b else (mins >= a or mins < b)
        if inside:
            period = w.get("period", "shoulder")
    rate = float(tou.get(period, tou.get("shoulder", config.get("rate", RATE))) or 0)
    return rate, period


def tariff_summary() -> Dict[str, Any]:
    rate, period = rate_at(now())
    return {"mode": config.get("tariffMode", "flat"), "rate": rate, "period": period,
            "tou": config.get("tou") or {}}


def rate_set() -> bool:
    """True once the user has actually configured an electricity rate. Until then
    the UI must not show any $/kWh figures — only a prompt to set the rate."""
    if config.get("rateSet"):
        return True
    if config.get("tariffMode") == "tou":
        return True
    try:
        return abs(float(config.get("rate", RATE)) - RATE) > 1e-9
    except Exception:
        return False


# ---- AER Energy Made Easy CDR proxy (no key needed; server-side to avoid CORS) ----

AER_RETAILERS = [
    {"id": "agl", "name": "AGL"}, {"id": "origin", "name": "Origin Energy"},
    {"id": "energyaustralia", "name": "EnergyAustralia"}, {"id": "ergon", "name": "Ergon Energy"},
    {"id": "amber", "name": "Amber Electric"}, {"id": "alinta", "name": "Alinta Energy"},
    {"id": "actewagl", "name": "ActewAGL"}, {"id": "dodo", "name": "Dodo Power & Gas"},
    {"id": "engie", "name": "ENGIE"}, {"id": "aurora", "name": "Aurora Energy"},
    {"id": "diamond", "name": "Diamond Energy"}, {"id": "discover", "name": "Discover Energy"},
    {"id": "energy-locals", "name": "Energy Locals"}, {"id": "blue-nrg", "name": "Blue NRG"},
    {"id": "ampol", "name": "Ampol Energy"}, {"id": "coles", "name": "Coles Energy"},
    {"id": "1st-energy", "name": "1st Energy"},
]
AER_BASE = "https://cdr.energymadeeasy.gov.au"


def _norm_price(v: Any) -> float:
    """CDR unit prices are $/kWh strings; some retailers publish cents. >2 ⇒ cents."""
    try:
        x = float(v)
    except Exception:
        return 0.0
    return round(x / 100.0, 4) if x > 2 else round(x, 4)


_AER_DAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def _aer_season_active(tp: Dict[str, Any], today_md: str) -> bool:
    """tariffPeriod startDate/endDate are 'MM-DD'; seasons may wrap the year."""
    st, en = str(tp.get("startDate") or ""), str(tp.get("endDate") or "")
    if not st or not en:
        return True
    return st <= today_md <= en if st <= en else (today_md >= st or today_md <= en)


def _parse_plan_rates(detail: Dict[str, Any]) -> Dict[str, Any]:
    """Extract usage rates ($/kWh), TOU windows and daily supply charge from a v3 plan.

    Live CDR v3 schema: electricityContract.tariffPeriod[] (seasonal blocks), each
    with rateBlockUType 'timeOfUseRates' or 'singleRate' and dailySupplyCharge.
    """
    contract = detail.get("electricityContract") or {}
    periods = contract.get("tariffPeriod") or []
    today_md = datetime.now().strftime("%m-%d")
    active = [t for t in periods if _aer_season_active(t, today_md)] or periods[:1]
    rates: Dict[str, float] = {}
    windows: List[Dict[str, Any]] = []
    supply = 0.0
    for tp in active:
        supply = max(supply, _norm_price(tp.get("dailySupplyCharge", 0)))
        sr = tp.get("singleRate") or {}
        if sr:
            price = _norm_price((sr.get("rates") or [{}])[0].get("unitPrice"))
            if price > 0:
                rates.setdefault("flat", price)
        for t in tp.get("timeOfUseRates") or []:
            price = _norm_price((t.get("rates") or [{}])[0].get("unitPrice"))
            label = str(t.get("type") or t.get("displayName") or "").upper()
            period = ("offpeak" if "OFF" in label else
                      "peak" if "PEAK" in label else
                      "shoulder" if "SHOULDER" in label else None)
            if period is None:  # ANYTIME / unlabelled → flat
                if price > 0:
                    rates.setdefault("flat", price)
                continue
            if price > 0:
                rates.setdefault(period, price)
            for tou in t.get("timeOfUse") or []:
                st, en = tou.get("startTime"), tou.get("endTime")
                if not st or not en:
                    continue
                days = [_AER_DAYS[d] for d in tou.get("days") or [] if d in _AER_DAYS] or list(range(7))
                en = "24:00" if str(en)[:5] == "23:59" else str(en)[:5]
                windows.append({"days": days, "from": str(st)[:5], "to": en, "period": period})
    return {"rates": rates, "windows": windows, "supply": supply}


def _plan_eligible(geo: Dict[str, Any], postcode: str) -> bool:
    geo = geo or {}
    inc = [str(p) for p in (geo.get("includedPostcodes") or geo.get("eligiblePostcodes") or [])]
    exc = [str(p) for p in (geo.get("excludedPostcodes") or [])]
    if postcode in exc:
        return False
    return not inc or postcode in inc


async def aer_fetch_plans(retailer: str, postcode: str) -> Dict[str, Any]:
    cache_key = f"{retailer}:{postcode}"
    hit = RT.plan_cache.get(cache_key)
    if hit and now() - hit["t"] < 3600:
        return hit["data"]
    headers = {"Accept": "application/json"}
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        url = f"{AER_BASE}/{retailer}/cds-au/v1/energy/plans?type=ALL&page-size=1000"
        plans: List[Dict[str, Any]] = []
        for _ in range(6):  # pagination safety cap
            r = await client.get(url, headers=dict(headers, **{"x-v": "1", "x-min-v": "1"}))
            r.raise_for_status()
            body = r.json()
            plans.extend((body.get("data") or {}).get("plans") or [])
            nxt = (body.get("links") or {}).get("next")
            if not nxt:
                break
            url = nxt
        # the list already carries geography — filter by postcode before detail lookups
        eligible = [p for p in plans
                    if str(p.get("fuelType", "ELECTRICITY")).upper() == "ELECTRICITY"
                    and str(p.get("customerType", "RESIDENTIAL")).upper() == "RESIDENTIAL"
                    and _plan_eligible(p.get("geography"), postcode)]
        sem = asyncio.Semaphore(8)
        out: List[Dict[str, Any]] = []
        detail_ok = 0

        async def detail(p: Dict[str, Any]):
            nonlocal detail_ok
            pid = p.get("planId")
            if not pid:
                return
            entry = {"id": pid, "name": p.get("displayName") or pid, "retailer": retailer,
                     "rates": {}, "windows": [], "supply": 0.0, "pricing": False}
            async with sem:
                try:
                    # Gateway quirk: only the v1 *path* is routed, but the detail
                    # payload requires x-v >= 3 (v1 header → 406, v3 path → 404).
                    r = await client.get(f"{AER_BASE}/{retailer}/cds-au/v1/energy/plans/{quote(str(pid), safe='')}",
                                         headers=dict(headers, **{"x-v": "3", "x-min-v": "1"}))
                    if r.status_code == 200:
                        d = (r.json().get("data") or {})
                        if _plan_eligible(d.get("geography") or p.get("geography"), postcode):
                            parsed = _parse_plan_rates(d)
                            entry.update(parsed)
                            entry["name"] = d.get("displayName") or entry["name"]
                            entry["pricing"] = bool(parsed["rates"])
                            if entry["pricing"]:
                                detail_ok += 1
                except Exception:
                    pass
            out.append(entry)
        # cap detail lookups so a 1000-plan retailer stays responsive
        await asyncio.gather(*[detail(p) for p in eligible[:80]])
    out.sort(key=lambda p: (not p["pricing"], p["name"]))
    data = {"ok": True, "retailer": retailer, "postcode": postcode, "plans": out,
            "scanned": len(plans), "eligible": len(eligible), "pricingAvailable": detail_ok > 0}
    RT.plan_cache[cache_key] = {"t": now(), "data": data}
    return data


# ---------------------------------------------------------------------------
# Solar: local inverter polling (Fronius + major brands) + generic WebSocket
# ---------------------------------------------------------------------------

SOLAR_BRANDS = [
    {"id": "fronius", "name": "Fronius (Solar API)"},
    {"id": "enphase", "name": "Enphase Envoy / IQ Gateway"},
    {"id": "solplanet", "name": "Solplanet / AISWEI"},
    {"id": "apsystems", "name": "APsystems EZ1"},
    {"id": "sma", "name": "SMA (WebConnect)"},
    {"id": "sungrow", "name": "Sungrow (Modbus)"},
    {"id": "huawei", "name": "Huawei SUN2000 (Modbus)"},
    {"id": "victron", "name": "Victron Energy (Modbus)"},
    {"id": "solaredge", "name": "SolarEdge (Modbus)"},
    {"id": "deye", "name": "Deye (Modbus)"},
    {"id": "solis", "name": "Solis (Modbus)"},
    {"id": "sofar", "name": "Sofar Solar (Modbus)"},
    {"id": "luxpower", "name": "LuxPower / EG4"},
    {"id": "custom", "name": "Custom WebSocket / HTTP JSON"},
]


async def _modbus_read(ip: str, port: int, unit: int, fc: int, addr: int, count: int,
                       timeout: float = 2.0) -> Optional[List[int]]:
    """Minimal Modbus TCP read (fc 3 holding / 4 input). Returns register list or None."""
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
        try:
            req = struct.pack(">HHHBBHH", 1, 0, 6, unit, fc, addr, count)
            writer.write(req)
            await writer.drain()
            head = await asyncio.wait_for(reader.readexactly(8), timeout)
            _, _, length, r_unit, r_fc = struct.unpack(">HHHBB", head)
            body = await asyncio.wait_for(reader.readexactly(length - 2), timeout)
            if r_fc & 0x80:
                return None
            n = body[0]
            return list(struct.unpack(">" + "H" * (n // 2), body[1:1 + n]))
        finally:
            writer.close()
    except Exception:
        return None


async def _sunspec_power(ip: str, port: int, unit: int = 1) -> Optional[float]:
    """Scan the SunSpec register map for inverter model 101/102/103 → AC power (W)."""
    for base in (40000, 0, 50000):
        regs = await _modbus_read(ip, port, unit, 3, base, 2)
        if not regs or regs[0] != 0x5375 or regs[1] != 0x6E53:  # "SunS"
            continue
        addr = base + 2
        for _ in range(40):
            hdr = await _modbus_read(ip, port, unit, 3, addr, 2)
            if not hdr:
                return None
            mid, mlen = hdr
            if mid == 0xFFFF:
                return None
            if mid in (101, 102, 103):
                # model 101/102/103: AC_Power at offset 14, AC_Power_SF at 15
                data = await _modbus_read(ip, port, unit, 3, addr + 2 + 14, 2)
                if not data:
                    return None
                raw = data[0] if data[0] < 0x8000 else data[0] - 0x10000
                sf = data[1] if data[1] < 0x8000 else data[1] - 0x10000
                if raw == -32768:
                    return None
                return float(raw * (10 ** sf))
            addr += 2 + mlen
        return None
    return None


async def solar_read_http(cfg: Dict[str, Any]) -> Optional[float]:
    brand, ip = cfg.get("brand", "fronius"), cfg.get("ip", "")
    port = int(cfg.get("port") or 0)
    if not ip:
        return None
    async with httpx.AsyncClient(timeout=4.0, verify=False) as client:
        if brand == "fronius":
            u = f"http://{ip}{':' + str(port) if port else ''}/solar_api/v1/GetPowerFlowRealtimeData.fcgi"
            d = (await client.get(u)).json()
            site = ((d.get("Body") or {}).get("Data") or {}).get("Site") or {}
            pv = site.get("P_PV")
            return max(0.0, float(pv)) if pv is not None else 0.0
        if brand == "enphase":
            u = f"https://{ip}{':' + str(port) if port else ''}/api/v1/production"
            d = (await client.get(u)).json()
            return max(0.0, float(d.get("wattsNow", 0)))
        if brand == "solplanet":
            u = f"http://{ip}:{port or 8484}/getdevdata.cgi?device=2" + (f"&sn={cfg['sn']}" if cfg.get("sn") else "")
            d = (await client.get(u)).json()
            return max(0.0, float(d.get("pac", 0)))
        if brand == "apsystems":
            u = f"http://{ip}:{port or 8050}/getOutputData"
            d = (await client.get(u)).json()
            body = d.get("body") or d
            p = body.get("power") or body.get("p") or []
            if isinstance(p, list):
                return max(0.0, sum(float(x) for x in p))
            return max(0.0, float(body.get("power", 0)))
        if brand == "sma":
            u = f"http://{ip}{':' + str(port) if port else ''}/dyn/getDashValues.json"
            r = await client.post(u, json={})
            d = r.json().get("result") or {}
            for dev in d.values():
                v = (dev.get("6100_40263F00") or {}).get("1")
                if v:
                    val = v[0].get("val")
                    if val is not None:
                        return max(0.0, float(val))
            return None
        if brand == "custom":
            u = cfg.get("wsUrl", "")
            if u.startswith("http"):
                d = (await client.get(u)).json()
                cur: Any = d
                for part in (cfg.get("jsonPath") or "").split("."):
                    if part:
                        cur = cur.get(part) if isinstance(cur, dict) else None
                return max(0.0, float(cur)) if cur is not None else None
    return None


async def solar_read_modbus(cfg: Dict[str, Any]) -> Optional[float]:
    brand, ip = cfg.get("brand"), cfg.get("ip", "")
    port = int(cfg.get("port") or 0)
    if not ip:
        return None
    if brand == "solaredge":
        for p in ([port] if port else [1502, 502]):
            w = await _sunspec_power(ip, p, 1)
            if w is not None:
                return max(0.0, w)
        return None
    if brand == "victron":
        for unit in (100, 0, 1):
            w = await _sunspec_power(ip, port or 502, unit)
            if w is not None:
                return max(0.0, w)
        return None
    if brand == "huawei":
        regs = await _modbus_read(ip, port or 502, 1, 3, 32064, 2)
        if regs:
            raw = (regs[0] << 16) | regs[1]
            if raw >= 0x80000000:
                raw -= 0x100000000
            return max(0.0, float(raw))
        return None
    if brand == "sungrow":
        regs = await _modbus_read(ip, port or 502, 1, 4, 5016, 2)
        if regs:
            return max(0.0, float((regs[0] << 16) | regs[1]))
        return None
    # Deye / Solis / Sofar / LuxPower: try SunSpec, then common total-power registers
    w = await _sunspec_power(ip, port or 502, 1)
    if w is not None:
        return max(0.0, w)
    for fc, addr, n in ((4, 3004, 2), (3, 672, 2), (4, 0x0006, 1)):
        regs = await _modbus_read(ip, port or 502, 1, fc, addr, n)
        if regs:
            raw = (regs[0] << 16) | regs[1] if n == 2 else regs[0]
            if 0 <= raw < 100000:
                return float(raw)
    return None


async def solar_ws_loop(cfg: Dict[str, Any]) -> None:
    """Generic WebSocket inverter feed: keep the latest watts from JSON messages."""
    import websockets
    while config.get("solar", {}).get("enabled") and config["solar"].get("brand") == "custom" \
            and config["solar"].get("wsUrl", "").startswith("ws"):
        # re-read each (re)connect so editing wsUrl/jsonPath in Settings takes
        # effect without a server restart
        cfg = config.get("solar") or {}
        url = cfg.get("wsUrl", "")
        path = [p for p in (cfg.get("jsonPath") or "").split(".") if p]
        try:
            async with websockets.connect(url, open_timeout=6, ping_interval=20) as ws:
                RT.solar["ok"] = True
                RT.solar["error"] = ""
                async for raw in ws:
                    if (config.get("solar") or {}).get("wsUrl", "") != url:
                        break   # feed URL changed — reconnect with the new one
                    try:
                        cur: Any = json.loads(raw)
                        for part in path:
                            cur = cur.get(part) if isinstance(cur, dict) else None
                        if cur is not None:
                            RT.solar.update(w=max(0.0, float(cur)), ts=now(), ok=True, error="")
                    except Exception:
                        continue
        except Exception as e:
            RT.solar.update(ok=False, error=str(e)[:120])
            await asyncio.sleep(10)


async def solar_loop() -> None:
    ws_task = None
    while True:
        cfg = config.get("solar") or {}
        try:
            if not cfg.get("enabled") or not (cfg.get("ip") or cfg.get("wsUrl")):
                RT.solar.update(w=0.0, ok=False, error="")
                if ws_task:
                    ws_task.cancel(); ws_task = None
                await asyncio.sleep(5)
                continue
            if cfg.get("brand") == "custom" and str(cfg.get("wsUrl", "")).startswith("ws"):
                if not ws_task or ws_task.done():
                    ws_task = asyncio.create_task(solar_ws_loop(cfg))
                await asyncio.sleep(5)
                continue
            if ws_task:
                ws_task.cancel(); ws_task = None
            w = await solar_read_http(cfg)
            if w is None:
                w = await solar_read_modbus(cfg)
            if w is None:
                RT.solar.update(ok=False, error="No response from inverter")
            else:
                RT.solar.update(w=w, ok=True, ts=now(), error="")
        except Exception as e:
            RT.solar.update(ok=False, error=str(e)[:120])
        await asyncio.sleep(max(5, int(cfg.get("pollSec", 10) or 10)))


def solar_w() -> float:
    s = config.get("solar") or {}
    if not s.get("enabled") or not RT.solar.get("ok"):
        return 0.0
    if now() - RT.solar.get("ts", 0) > 120:   # stale feed ⇒ don't credit solar
        return 0.0
    return float(RT.solar.get("w", 0))


# ---------------------------------------------------------------------------
# Temperature logging + analytics
# ---------------------------------------------------------------------------

async def maybe_log() -> None:
    if now() - RT.last_log < LOG_INTERVAL or not RT.state.get("aircons"):
        return
    RT.last_log = now()
    rotate_logs()
    snap: Dict[str, Any] = {"t": int(now()), "ac": {}}
    if (config.get("solar") or {}).get("enabled"):
        snap["solar"] = round(solar_w(), 1)
    for ac_id, ac in RT.state["aircons"].items():
        info = ac.get("info", {})
        entry = {
            "state": info.get("state"), "mode": info.get("mode"),
            "fan": info.get("fan"), "set": info.get("setTemp"),
            "zones": {},
        }
        for z_id, z in (ac.get("zones") or {}).items():
            entry["zones"][z_id] = {
                "m": z.get("measuredTemp"), "s": z.get("setTemp"),
                "open": 1 if z.get("state") == "open" else 0,
            }
        snap["ac"][ac_id] = entry
    f = LOGS / f"temps-{date.today().isoformat()}.jsonl"
    try:
        with open(f, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(snap, ensure_ascii=False) + "\n")
    except Exception:
        pass


# Parsed-log cache: completed daily files never change, so parse each file once
# (keyed by mtime+size). Only today's growing file is re-read. This is what makes
# 7d/30d/6mo range switches fast on the low-power host.
_ROWS_CACHE: Dict[str, Any] = {}


def _file_rows(f) -> List[Dict[str, Any]]:
    try:
        st = f.stat()
        key = str(f)
        hit = _ROWS_CACHE.get(key)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2]
        rows: List[Dict[str, Any]] = []
        with open(f, "r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
        _ROWS_CACHE[key] = (st.st_mtime, st.st_size, rows)
        while len(_ROWS_CACHE) > 40:   # bound RAM on the low-power host
            _ROWS_CACHE.pop(next(iter(_ROWS_CACHE)))
        return rows
    except Exception:
        return []


def read_history(hours: float, max_points: int = 500, day: Optional[str] = None) -> List[Dict[str, Any]]:
    if day:
        start = datetime.fromisoformat(day).timestamp()
        cutoff, end = start, start + 86400
    else:
        cutoff, end = now() - hours * 3600, now() + 1
    days = sorted(LOGS.glob("temps-*.jsonl"))
    rows: List[Dict[str, Any]] = []
    for f in days:
        try:
            d = f.stem.replace("temps-", "")
            fd = datetime.fromisoformat(d).timestamp()
            if fd + 86400 < cutoff or fd > end:
                continue
            rows.extend(r for r in _file_rows(f) if cutoff <= r.get("t", 0) < end)
        except Exception:
            continue
    rows.sort(key=lambda r: r["t"])
    if len(rows) > max_points:
        step = len(rows) / max_points
        rows = [rows[int(i * step)] for i in range(max_points)]
    return rows


def rotate_logs() -> None:
    """Keep ~6 months of history active; older daily files move to archive/."""
    arch = LOGS / "archive"
    cutoff = date.today() - timedelta(days=183)
    for f in LOGS.glob("temps-*.jsonl"):
        try:
            d = date.fromisoformat(f.stem.replace("temps-", ""))
        except Exception:
            continue
        if d < cutoff:
            arch.mkdir(exist_ok=True)
            f.replace(arch / f.name)

# ---------------------------------------------------------------------------
# Automation engine
# ---------------------------------------------------------------------------

def get_path(state: Dict[str, Any], path: str) -> Any:
    cur: Any = state
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def eval_condition(cond: Dict[str, Any], flat: Dict[str, Any], prev: Dict[str, Any], aid: str) -> bool:
    ctype = cond.get("type")
    if ctype == "temp":
        zone = cond.get("zone", "z01")
        ac = cond.get("ac", "ac1")
        temp = flat.get(f"{ac}.zones.{zone}.measuredTemp")
        if temp is None or temp == 0:
            return False
        val = float(cond.get("value", 24))
        cmp_ = cond.get("cmp", "above")
        hyst = 0.2
        key = f"{aid}:{cond.get('id', '')}:h"
        was = RT.cond_latched.get(key, False)
        if cmp_ == "above":
            res = temp > val + (0 if not was else -hyst)
        elif cmp_ == "below":
            res = temp < val - (0 if not was else -hyst)
        else:  # reaches
            res = abs(temp - val) <= 0.15
        RT.cond_latched[key] = res
        return res
    if ctype == "time":
        t = datetime.now()
        mins = t.hour * 60 + t.minute
        def to_min(s: str) -> int:
            h, m = s.split(":")
            return int(h) * 60 + int(m)
        a, b = to_min(cond.get("from", "00:00")), to_min(cond.get("to", "23:59"))
        return (a <= mins <= b) if a <= b else (mins >= a or mins <= b)
    if ctype == "days":
        return datetime.now().weekday() in (cond.get("days") or [])
    if ctype == "state":
        return str(flat.get(cond.get("path", ""))) == str(cond.get("equals"))
    if ctype == "change":
        path = cond.get("path", "")
        if path not in prev:
            return False
        return flat.get(path) != prev.get(path)
    if ctype == "sun":
        st = sun_times()
        ts = st.get(cond.get("event", "sunset"))
        if ts is None:
            return False
        offset = float(cond.get("offset", 0)) * 60
        target = ts + offset
        return abs(now() - target) <= AUTOMATION_TICK * 1.5
    return False


def eval_tree(node: Dict[str, Any], flat: Dict[str, Any], prev: Dict[str, Any], aid: str) -> bool:
    if "op" in node and "conditions" in node:
        results = [eval_tree(c, flat, prev, aid) for c in node["conditions"]]
        if not results:
            return False
        return all(results) if node["op"] == "and" else any(results)
    return eval_condition(node, flat, prev, aid)


async def run_actions(actions: List[Dict[str, Any]]) -> None:
    for act in actions:
        if act.get("type") == "vacation":
            pa = primary_ac()
            if not pa:
                continue
            ac_id, ac = pa
            zp = {zid: {"state": "open"} for zid in (ac.get("zones") or {})}
            await apply_change({ac_id: {"info": {"state": "on", "mode": "vent", "fan": "high",
                                                 "countDownToOff": 30}, "zones": zp}},
                               source="automation")
        elif act.get("type") == "preset":
            p = presets["presets"].get(act.get("id"))
            if p:
                payload = with_scene_duration(p)
                for inp in p.get("inputs") or []:
                    payload = apply_scene_input(payload, inp, inp.get("default"))
                await apply_change(payload, source="automation-preset")
        elif act.get("type") == "set":
            payload = act.get("payload", {})
            dur = float(act.get("duration") or 0)
            target = act.get("timerTarget")  # "system" or a zone id
            if dur > 0 and target == "system":
                payload = json.loads(json.dumps(payload))
                for ac in payload.values():
                    if isinstance(ac, dict):
                        ac.setdefault("info", {})["countDownToOff"] = dur
            await apply_change(payload, source="automation")
            if dur > 0 and target and target != "system":
                await set_room_timer(target, dur)
            for zid in act.get("timerTargets") or []:
                if dur > 0:
                    await set_room_timer(zid, dur)


async def automation_loop() -> None:
    while True:
        await asyncio.sleep(AUTOMATION_TICK)
        try:
            if not RT.state.get("aircons"):
                continue
            flat = flatten_state(RT.state)
            prev = RT.prev_flat
            RT.prev_flat = flat
            for aid, rule in list(automations["automations"].items()):
                if not rule.get("enabled", True):
                    continue
                try:
                    matched = eval_tree(rule.get("when", {}), flat, prev, aid)
                except Exception:
                    continue
                key = f"{aid}:fired"
                was = RT.cond_latched.get(key, False)
                RT.cond_latched[key] = matched
                if not matched or was:
                    continue  # edge-triggered: fire on false->true only
                cooldown = float(rule.get("cooldown", 10)) * 60
                if now() - RT.last_fired.get(aid, 0) < cooldown:
                    continue
                RT.last_fired[aid] = now()
                await run_actions(rule.get("actions", []))
                entry = {"t": int(now()), "id": aid, "name": rule.get("name", aid)}
                automation_log.append(entry)
                del automation_log[:-200]
                save_json(AUTOLOG_F, automation_log)
                rule["lastRun"] = entry["t"]
                if rule.get("once"):
                    # one-time automation: delete itself after running (recoverable
                    # from Recently Deleted for 30 days like any other deletion)
                    automations["automations"].pop(aid, None)
                    trash.setdefault("automations", {})[aid] = dict(rule, deletedAt=now())
                    save_json(TRASH_F, trash)
                    entry["once"] = True
                save_json(AUTOMATIONS_F, automations)
                await broadcast({"type": "automation", "payload": entry})
                if rule.get("once"):
                    await broadcast({"type": "automations", "payload": automations["automations"]})
        except Exception:
            continue


def zone_display(zid: str) -> str:
    override = ((ui_prefs.get("zones") or {}).get(zid) or {}).get("name")
    if override:
        return override
    for ac in (RT.state.get("aircons") or {}).values():
        z = (ac.get("zones") or {}).get(zid)
        if z:
            return z.get("name", zid)
    return zid


def describe_payload(payload: Dict[str, Any]) -> List[str]:
    """Human-readable change descriptions for the activity feed."""
    out: List[str] = []
    for ac_id, ac in payload.items():
        if not isinstance(ac, dict):
            continue
        inf = ac.get("info") or {}
        if "state" in inf:
            out.append("System turned " + ("on" if inf["state"] == "on" else "off"))
        if "mode" in inf:
            out.append(f"Mode → {str(inf['mode']).capitalize()}")
        if "fan" in inf:
            out.append(f"Fan → {inf['fan']}")
        if "setTemp" in inf:
            out.append(f"Target → {inf['setTemp']}°")
        if "myZone" in inf:
            zid = next((z for z, zz in ((RT.state.get("aircons") or {}).get(ac_id, {}).get("zones") or {}).items()
                        if zz.get("number") == inf["myZone"]), None)
            out.append(f"Main room → {zone_display(zid) if zid else inf['myZone']}")
        if "countDownToOff" in inf:
            v = inf["countDownToOff"]
            out.append(f"Sleep timer → {v:g} min" if v else "Sleep timer cleared")
        if "countDownToOn" in inf:
            v = inf["countDownToOn"]
            out.append(f"Start timer → {v:g} min" if v else "Start timer cleared")
        for zid, z in (ac.get("zones") or {}).items():
            nm = zone_display(zid)
            if "state" in z:
                out.append(f"{nm} {'opened' if z['state'] == 'open' else 'closed'}")
            if "setTemp" in z:
                out.append(f"{nm} target → {z['setTemp']}°")
            if "value" in z:
                out.append(f"{nm} airflow → {z['value']}%")
            if "name" in z:
                out.append(f"Room renamed → {z['name']}")
    return out


async def log_activity(text: str, client: str = "") -> None:
    entry = {"t": int(now()), "text": text, "client": client or "System"}
    activity.append(entry)
    del activity[:-500]
    save_json(ACTIVITY_F, activity)
    await broadcast({"type": "activity", "payload": entry})


def guard_user_payload(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Block user actions that close the main room or reopen a budget-locked room."""
    for ac_id, ac in payload.items():
        if not isinstance(ac, dict):
            continue
        live = (RT.state.get("aircons") or {}).get(ac_id) or {}
        info = live.get("info") or {}
        zones = live.get("zones") or {}
        inf = ac.get("info") or {}
        for zid, z in (ac.get("zones") or {}).items():
            zz = zones.get(zid)
            if not zz:
                continue
            if z.get("state") == "close" and zz.get("type", 0) != 0 \
                    and zz.get("number") == info.get("myZone") and "myZone" not in inf \
                    and inf.get("state") != "off":
                return {"ok": False, "error": "main-room", "zone": zid, "name": zone_display(zid)}
            st = room_budget_state.get(zid) or {}
            if z.get("state") == "open" and st.get("locked") and not st.get("override"):
                return {"ok": False, "error": "budget-locked", "zone": zid, "name": zone_display(zid)}
    return None


async def apply_change(payload: Dict[str, Any], source: str = "user", client: str = "") -> Dict[str, Any]:
    if source == "user":
        blocked = guard_user_payload(payload)
        if blocked:
            return blocked
    apply_optimistic(payload)
    await push_state()
    ok = await send_to_device(payload)
    if not ok and not RT.demo:
        RT.fail_count += 1
        if RT.fail_count >= 3 and RT.connected:
            RT.connected = False
            asyncio.create_task(ensure_connection())
    if ok:
        who = client if source == "user" else {
            "automation": "Automation", "automation-preset": "Automation",
            "preset": "Scene", "budget": "Budget guard", "room-timer": "Room timer",
            "window-guard": "Window guard", "precool": "Pre-conditioning",
        }.get(source, source)
        for line in describe_payload(payload):
            await log_activity(line, who or "System")
    return {"ok": ok, "source": source}


async def check_open_windows() -> None:
    """A room warming ≥2° within a minute while cooling is losing cooled air —
    close it and tell everyone why. Uses the live poll stream, no extra hardware."""
    ac_id, ac = primary_ac() or (None, None)
    if not ac:
        return
    info = ac.get("info") or {}
    if info.get("state") != "on" or info.get("mode") not in ("cool", "dry", "auto"):
        RT.temp_hist.clear()
        return
    t = now()
    for zid, z in (ac.get("zones") or {}).items():
        m = z.get("measuredTemp")
        if z.get("type", 0) == 0 or not m or m <= 0:
            continue
        dq = RT.temp_hist.setdefault(zid, deque(maxlen=40))
        dq.append((t, float(m)))
        while dq and t - dq[0][0] > 75:
            dq.popleft()
        if z.get("state") != "open" or len(dq) < 2:
            continue
        old_t, old_m = dq[0]
        if 20 <= t - old_t <= 75 and float(m) - old_m >= 2.0 \
                and t - RT.window_cooldown.get(zid, 0) > 600:
            RT.window_cooldown[zid] = t
            delta = round(float(m) - old_m, 1)
            await apply_change({ac_id: {"zones": {zid: {"state": "close"}}}}, source="window-guard")
            await broadcast({"type": "window", "payload": {
                "zone": zid, "name": zone_display(zid), "delta": delta}})
            await log_activity(f"{zone_display(zid)} closed — warmed {delta}° in a minute while cooling (possible open window)", "Window guard")

# ---------------------------------------------------------------------------
# Per-room timers (backend-driven) + main-room handoff
# ---------------------------------------------------------------------------

async def set_room_timer(zone: str, minutes: float) -> None:
    minutes = float(minutes or 0)
    if minutes <= 0:
        room_timers.pop(zone, None)
    else:
        room_timers[zone] = {"until": now() + minutes * 60.0, "minutes": minutes}
    save_json(ROOMTIMERS_F, room_timers)
    await push_state()


def primary_ac() -> Optional[tuple]:
    for ac_id, ac in (RT.state.get("aircons") or {}).items():
        return ac_id, ac
    return None


async def check_room_timers() -> None:
    """Close rooms whose timer expired. If the main room (myZone) expires while
    the system is on, hand the main-room status to another open sensor room; if
    there is none, switch the whole system off. The home system timer is separate."""
    if not RT.state.get("aircons"):
        return
    t = now()
    expired = [z for z, tm in list(room_timers.items()) if tm.get("until", 0) <= t]
    if not expired:
        return
    for zone in expired:
        room_timers.pop(zone, None)
        pa = primary_ac()
        if not pa:
            continue
        ac_id, ac = pa
        info = ac.get("info", {})
        zones = ac.get("zones", {})
        z = zones.get(zone)
        if not z:
            continue
        payload: Dict[str, Any] = {ac_id: {"zones": {zone: {"state": "close"}}}}
        is_main = z.get("type", 0) != 0 and z.get("number") == info.get("myZone")
        event = "closed"
        if is_main and info.get("state") == "on":
            cand = [zz for zid, zz in zones.items()
                    if zid != zone and zz.get("type", 0) != 0 and zz.get("state") == "open"]
            cand.sort(key=lambda zz: zz.get("number", 0))
            if cand:
                payload[ac_id]["info"] = {"myZone": cand[0]["number"]}
                event = "handoff"
            else:
                payload[ac_id]["info"] = {"state": "off"}
                event = "off"
        await apply_change(payload, source="room-timer")
        await broadcast({"type": "roomtimer",
                         "payload": {"zone": zone, "name": z.get("name", zone), "event": event}})
    save_json(ROOMTIMERS_F, room_timers)
    await push_state()

# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@app.get("/api/state")
async def api_state():
    return public_state()


@app.post("/api/set")
async def api_set(request: Request):
    body = await request.json()
    payload = body.get("payload") or {}
    if not payload:
        return JSONResponse({"ok": False, "error": "empty payload"}, status_code=400)
    return await apply_change(payload, client=str(body.get("client") or "")[:60])


@app.post("/api/roomtimer")
async def api_roomtimer(request: Request):
    body = await request.json()
    zone = str(body.get("zone", "")).strip()
    if not zone:
        return JSONResponse({"ok": False, "error": "missing zone"}, status_code=400)
    minutes = float(body.get("minutes", 0) or 0)
    await set_room_timer(zone, minutes)
    return {"ok": True, "zone": zone, "minutes": minutes}


@app.delete("/api/roomtimer/{zone}")
async def api_roomtimer_delete(zone: str):
    await set_room_timer(zone, 0)
    return {"ok": True, "zone": zone}


@app.post("/api/discover")
async def api_discover():
    asyncio.create_task(ensure_connection())
    return {"ok": True, "discovering": True}


@app.post("/api/connect")
async def api_connect(request: Request):
    """Manual IP entry from the boot screen."""
    body = await request.json()
    raw = str(body.get("ip", "")).strip()
    raw = raw.replace("http://", "").replace("https://", "").split("/")[0]
    if ":" in raw:
        raw = raw.split(":")[0]
    if not raw:
        return JSONResponse({"ok": False, "error": "empty address"}, status_code=400)
    RT.device_ip = raw
    config["device_ip"] = raw
    save_json(CONFIG_F, config)
    RT.fail_count = 0
    async with httpx.AsyncClient() as client:
        ok = await probe(raw, client)
    if ok:
        RT.connected = True
        RT.last_poll = now()
        RT.last_error = ""
    else:
        RT.connected = False
        RT.last_error = f"No controller responded at {raw}:2025"
        asyncio.create_task(ensure_connection())
    await push_state()
    return {"ok": ok, "connected": RT.connected, "ip": raw}


@app.get("/api/settings")
async def api_get_settings():
    return {"config": config, "ui": ui_prefs}


@app.post("/api/settings")
async def api_set_settings(request: Request):
    body = await request.json()
    if "config" in body:
        cfg = body["config"]
        # PIN protection: general budget keys and room-budget keys
        if any(k in cfg for k in ("budgetDaily", "budgetAction")) and not pin_ok("general", body.get("pin")):
            return JSONResponse({"ok": False, "error": "pin"}, status_code=403)
        if "roomBudgets" in cfg and not pin_ok("rooms", body.get("pin")):
            return JSONResponse({"ok": False, "error": "pin"}, status_code=403)
        # PIN changes go through /api/pin only
        cfg.pop("pinBudget", None)
        cfg.pop("pinRooms", None)
        config.update(cfg)
        save_json(CONFIG_F, config)
    if "ui" in body:
        deep_merge(ui_prefs, body["ui"])
        save_json(UI_F, ui_prefs)
    await broadcast({"type": "settings", "payload": {"config": config, "ui": ui_prefs}})
    return {"ok": True}


# ---- PIN management (optional; reset via a server-generated maths challenge) ----

@app.get("/api/pin/challenge")
async def api_pin_challenge():
    a, b = random.randint(3, 19), random.randint(3, 12)
    op = random.choice(["+", "×"])
    cid = uuid.uuid4().hex[:10]
    RT.pin_challenges[cid] = {"answer": a + b if op == "+" else a * b, "t": now()}
    for k, v in list(RT.pin_challenges.items()):
        if now() - v["t"] > 600:
            RT.pin_challenges.pop(k, None)
    return {"id": cid, "question": f"{a} {op} {b}"}


@app.post("/api/pin")
async def api_pin(request: Request):
    body = await request.json()
    scope = body.get("scope", "general")
    if scope not in ("general", "rooms"):
        return JSONResponse({"ok": False, "error": "bad scope"}, status_code=400)
    key = "pinBudget" if scope == "general" else "pinRooms"
    action = body.get("action", "verify")
    pin = str(body.get("pin") or "")
    if action == "verify":
        return {"ok": pin_ok(scope, pin)}
    if action in ("set", "clear"):
        if config.get(key) and not pin_ok(scope, body.get("oldPin")):
            return JSONResponse({"ok": False, "error": "pin"}, status_code=403)
        if action == "set":
            if not (4 <= len(pin) <= 8 and pin.isdigit()):
                return JSONResponse({"ok": False, "error": "PIN must be 4–8 digits"}, status_code=400)
            config[key] = pin_hash(pin)
        else:
            config[key] = ""
        save_json(CONFIG_F, config)
        await broadcast({"type": "settings", "payload": {"config": config, "ui": ui_prefs}})
        return {"ok": True}
    if action == "reset":
        ch = RT.pin_challenges.pop(str(body.get("challengeId") or ""), None)
        if not ch or now() - ch["t"] > 600:
            return JSONResponse({"ok": False, "error": "challenge expired — try again"}, status_code=400)
        try:
            correct = int(str(body.get("answer")).strip()) == ch["answer"]
        except Exception:
            correct = False
        if not correct:
            return JSONResponse({"ok": False, "error": "wrong answer"}, status_code=403)
        if not (4 <= len(pin) <= 8 and pin.isdigit()):
            return JSONResponse({"ok": False, "error": "PIN must be 4–8 digits"}, status_code=400)
        config[key] = pin_hash(pin)
        save_json(CONFIG_F, config)
        await broadcast({"type": "settings", "payload": {"config": config, "ui": ui_prefs}})
        return {"ok": True}
    return JSONResponse({"ok": False, "error": "bad action"}, status_code=400)


@app.post("/api/roombudget/override")
async def api_roombudget_override(request: Request):
    body = await request.json()
    zid = str(body.get("zone") or "")
    if not pin_ok("rooms", body.get("pin")):
        return JSONResponse({"ok": False, "error": "pin"}, status_code=403)
    st = room_budget_state.get(zid)
    if not st:
        return JSONResponse({"ok": False, "error": "no budget state"}, status_code=404)
    st.update(locked=False, override=True, stage=0)
    save_json(RBS_F, room_budget_state)
    await log_activity(f"{zone_display(zid)} budget overridden until midnight", str(body.get("client") or "User"))
    await push_state()
    return {"ok": True}


# ---- presets ----

@app.get("/api/presets")
async def api_presets():
    return presets


@app.post("/api/presets")
async def api_save_preset(request: Request):
    body = await request.json()
    pid = body.get("id") or f"p{uuid.uuid4().hex[:8]}"
    if pid not in presets["presets"] and len(presets["presets"]) >= MAX_ITEMS:
        return JSONResponse({"ok": False, "error": "limit",
                             "message": f"Limit of {MAX_ITEMS} scenes reached"}, status_code=400)
    body["id"] = pid
    presets["presets"][pid] = body
    save_json(PRESETS_F, presets)
    await broadcast({"type": "presets", "payload": presets})
    return {"ok": True, "id": pid}


def purge_trash() -> None:
    cutoff = now() - 30 * 86400
    changed = False
    for kind in ("presets", "automations"):
        for tid, item in list(trash.get(kind, {}).items()):
            if item.get("deletedAt", 0) < cutoff:
                trash[kind].pop(tid, None)
                changed = True
    if changed:
        save_json(TRASH_F, trash)


@app.delete("/api/presets/{pid}")
async def api_delete_preset(pid: str):
    p = presets["presets"].pop(pid, None)
    if p:
        trash.setdefault("presets", {})[pid] = dict(p, deletedAt=now())
        save_json(TRASH_F, trash)
    save_json(PRESETS_F, presets)
    await broadcast({"type": "presets", "payload": presets})
    return {"ok": True}


def with_scene_duration(p: Dict[str, Any]) -> Dict[str, Any]:
    """If a scene turns the system on and has a duration, run it for that long
    using the controller's system-wide countDownToOff timer."""
    payload = json.loads(json.dumps(p.get("payload", {})))
    dur = float(p.get("duration") or 0)
    if dur > 0:
        for ac in payload.values():
            if isinstance(ac, dict) and (ac.get("info") or {}).get("state") == "on":
                ac.setdefault("info", {})["countDownToOff"] = dur
    return payload


@app.post("/api/presets/{pid}/apply")
async def api_apply_preset(pid: str, request: Request):
    p = presets["presets"].get(pid)
    if not p:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    payload = with_scene_duration(p)
    # scene inputs: caller may supply values; otherwise defaults are used
    for inp in p.get("inputs") or []:
        val = (body.get("inputs") or {}).get(inp.get("key"), inp.get("default"))
        payload = apply_scene_input(payload, inp, val)
    if p.get("precool", {}).get("enabled"):
        pc = dict(p["precool"])
        if (body.get("inputs") or {}).get("precool.by"):
            pc["by"] = body["inputs"]["precool.by"]
        precool_state.setdefault("scenes", {})[pid] = dict(pc, name=p.get("name", "Scene"), once=True)
        save_json(PRECOOL_F, precool_state)
        await broadcast({"type": "precool", "payload": {"event": "scheduled", "name": p.get("name", "Scene"),
                                                        "zone": pc.get("zone"), "by": pc.get("by")}})
    return await apply_change(payload, source="preset", client=str(body.get("client") or "")[:60])


def apply_scene_input(payload: Dict[str, Any], inp: Dict[str, Any], val: Any) -> Dict[str, Any]:
    """Substitute a user-supplied input value into a scene payload copy."""
    if val is None or val == "":
        return payload
    target = inp.get("target", "")
    payload = json.loads(json.dumps(payload))
    try:
        if target == "duration":
            for ac in payload.values():
                if isinstance(ac, dict) and (ac.get("info") or {}).get("state") == "on":
                    ac.setdefault("info", {})["countDownToOff"] = float(val)
        elif target == "system.setTemp":
            for ac in payload.values():
                if isinstance(ac, dict):
                    ac.setdefault("info", {})["setTemp"] = float(val)
        elif target.startswith("zone."):
            zid = target.split(".")[1]
            for ac in payload.values():
                if isinstance(ac, dict):
                    ac.setdefault("zones", {}).setdefault(zid, {})["setTemp"] = float(val)
    except Exception:
        pass
    return payload


# ---- automations ----

@app.get("/api/automations")
async def api_automations():
    return {"automations": automations["automations"], "log": automation_log[-50:]}


def vacation_rule() -> Dict[str, Any]:
    """Prebuilt Vacation Mode: enabling it runs all rooms in fan mode (high) for
    30 minutes, then it disables itself ready for the next trip. No scenes used."""
    return {"id": "vacation", "name": "Vacation Mode", "prebuilt": True, "enabled": False,
            "cooldown": 0, "when": {"op": "and", "conditions": []},
            "actions": [{"type": "vacation"}],
            "hint": "Turn on to circulate air in every room (fan mode, high) for 30 minutes."}


@app.post("/api/automations")
async def api_save_automation(request: Request):
    body = await request.json()
    aid = body.get("id") or f"a{uuid.uuid4().hex[:8]}"
    if aid not in automations["automations"] and len(automations["automations"]) >= MAX_ITEMS:
        return JSONResponse({"ok": False, "error": "limit",
                             "message": f"Limit of {MAX_ITEMS} automations reached"}, status_code=400)
    body["id"] = aid
    was_enabled = (automations["automations"].get(aid) or {}).get("enabled", False)
    automations["automations"][aid] = body
    save_json(AUTOMATIONS_F, automations)
    await broadcast({"type": "automations", "payload": automations["automations"]})
    # Vacation Mode fires the moment it is enabled, then switches itself off
    if body.get("prebuilt") and body.get("enabled") and not was_enabled:
        await run_actions(body.get("actions", []))
        entry = {"t": int(now()), "id": aid, "name": body.get("name", aid), "manual": True}
        automation_log.append(entry)
        save_json(AUTOLOG_F, automation_log)
        await broadcast({"type": "automation", "payload": entry})
        body["enabled"] = False
        body["lastRun"] = entry["t"]
        save_json(AUTOMATIONS_F, automations)
        await broadcast({"type": "automations", "payload": automations["automations"]})
    return {"ok": True, "id": aid}


@app.delete("/api/automations/{aid}")
async def api_delete_automation(aid: str):
    a = automations["automations"].pop(aid, None)
    if a:
        trash.setdefault("automations", {})[aid] = dict(a, deletedAt=now())
        save_json(TRASH_F, trash)
    if aid == "vacation":
        config["vacationRemoved"] = True
        save_json(CONFIG_F, config)
    save_json(AUTOMATIONS_F, automations)
    await broadcast({"type": "automations", "payload": automations["automations"]})
    return {"ok": True}


@app.post("/api/automations/vacation/install")
async def api_vacation_install():
    if "vacation" in automations["automations"]:
        return {"ok": True, "id": "vacation", "existing": True}
    if len(automations["automations"]) >= MAX_ITEMS:
        return JSONResponse({"ok": False, "error": "limit"}, status_code=400)
    automations["automations"]["vacation"] = vacation_rule()
    trash.get("automations", {}).pop("vacation", None)
    config["vacationRemoved"] = False
    save_json(AUTOMATIONS_F, automations)
    save_json(TRASH_F, trash)
    save_json(CONFIG_F, config)
    await broadcast({"type": "automations", "payload": automations["automations"]})
    return {"ok": True, "id": "vacation"}


@app.post("/api/automations/{aid}/run")
async def api_run_automation(aid: str):
    rule = automations["automations"].get(aid)
    if not rule:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    await run_actions(rule.get("actions", []))
    entry = {"t": int(now()), "id": aid, "name": rule.get("name", aid), "manual": True}
    automation_log.append(entry)
    save_json(AUTOLOG_F, automation_log)
    await broadcast({"type": "automation", "payload": entry})
    return {"ok": True}


@app.post("/api/automations/test")
async def api_test_automation(request: Request):
    """Dry-run: execute a draft automation's actions without saving the rule."""
    body = await request.json()
    actions = body.get("actions") or []
    await run_actions(actions)
    entry = {"t": int(now()), "id": "test", "name": body.get("name") or "Test run", "manual": True}
    automation_log.append(entry)
    save_json(AUTOLOG_F, automation_log)
    await broadcast({"type": "automation", "payload": entry})
    return {"ok": True}


# ---- recently deleted (30-day retention) ----

@app.get("/api/trash")
async def api_trash():
    purge_trash()
    return trash


@app.post("/api/trash/restore")
async def api_trash_restore(request: Request):
    body = await request.json()
    kind, tid = body.get("kind"), str(body.get("id") or "")
    if kind not in ("presets", "automations"):
        return JSONResponse({"ok": False, "error": "bad kind"}, status_code=400)
    item = trash.get(kind, {}).pop(tid, None)
    if not item:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    item.pop("deletedAt", None)
    store = presets["presets"] if kind == "presets" else automations["automations"]
    if len(store) >= MAX_ITEMS:
        trash[kind][tid] = dict(item, deletedAt=now())
        return JSONResponse({"ok": False, "error": "limit",
                             "message": f"Limit of {MAX_ITEMS} reached — delete something first"}, status_code=400)
    store[tid] = item
    if kind == "presets":
        save_json(PRESETS_F, presets)
        await broadcast({"type": "presets", "payload": presets})
    else:
        if tid == "vacation":
            config["vacationRemoved"] = False
            save_json(CONFIG_F, config)
        save_json(AUTOMATIONS_F, automations)
        await broadcast({"type": "automations", "payload": automations["automations"]})
    save_json(TRASH_F, trash)
    return {"ok": True}


@app.delete("/api/trash/{kind}/{tid}")
async def api_trash_delete(kind: str, tid: str):
    if kind in ("presets", "automations"):
        trash.get(kind, {}).pop(tid, None)
        save_json(TRASH_F, trash)
    return {"ok": True}


@app.get("/api/activity")
async def api_activity():
    return {"activity": activity[-200:]}


# ---- history / analytics ----

@app.get("/api/history")
async def api_history(hours: float = 24, max: int = 500, date: Optional[str] = None):
    rows = await asyncio.to_thread(read_history, hours, max, date)
    return {"rows": rows, "hours": hours, "date": date}


@app.get("/api/history.csv")
async def api_history_csv(hours: float = 24, date: Optional[str] = None):
    def build() -> str:
        rows = read_history(hours, 100000, date)
        buf = io.StringIO()
        w = csv.writer(buf)
        zone_ids: List[str] = []
        for r in rows:
            for ac in r.get("ac", {}).values():
                for z in ac.get("zones", {}):
                    if z not in zone_ids:
                        zone_ids.append(z)
        zone_ids.sort()
        w.writerow(["time"] + [f"{z}_measured" for z in zone_ids] + [f"{z}_target" for z in zone_ids] + ["mode", "state", "fan"])
        for r in rows:
            ac = next(iter(r.get("ac", {}).values()), {})
            zs = ac.get("zones", {})
            w.writerow(
                [datetime.fromtimestamp(r["t"]).isoformat(timespec="seconds")]
                + [zs.get(z, {}).get("m", "") for z in zone_ids]
                + [zs.get(z, {}).get("s", "") for z in zone_ids]
                + [ac.get("mode", ""), ac.get("state", ""), ac.get("fan", "")]
            )
        return buf.getvalue()
    # parsing + writing up to 100k rows must not block the event loop
    text = await asyncio.to_thread(build)
    return PlainTextResponse(text, media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=betterair-history.csv"})


@app.get("/api/analytics")
async def api_analytics(hours: float = 24, date: Optional[str] = None):
    rows = await asyncio.to_thread(read_history, hours, 100000, date)
    out: Dict[str, Any] = {"hours": hours, "samples": len(rows), "zones": {}}
    if not rows:
        return out
    ac_id = next(iter(rows[-1].get("ac", {})), None)
    if not ac_id:
        return out
    series: Dict[str, List] = {}
    for r in rows:
        ac = r.get("ac", {}).get(ac_id, {})
        for z_id, z in ac.get("zones", {}).items():
            m = z.get("m")
            if m is None or m == 0:
                continue
            series.setdefault(z_id, []).append((r["t"], m, z.get("s"), z.get("open", 0)))
    for z_id, pts in series.items():
        temps = [p[1] for p in pts]
        # trend over last 30 minutes
        recent = [p for p in pts if p[0] >= now() - 1800]
        trend = None
        if len(recent) >= 3:
            dt_h = (recent[-1][0] - recent[0][0]) / 3600
            if dt_h > 0.05:
                trend = round((recent[-1][1] - recent[0][1]) / dt_h, 2)
        out["zones"][z_id] = {
            "min": round(min(temps), 1), "max": round(max(temps), 1),
            "avg": round(sum(temps) / len(temps), 2),
            "current": temps[-1], "trendPerHour": trend,
            "samples": len(temps),
        }
    return out

# ---------------------------------------------------------------------------
# Running-cost estimation ($0.30 per kWh)
# ---------------------------------------------------------------------------

RATE = 0.30  # $ per kWh

# Typical rated electrical input (kW) for ducted reverse-cycle systems paired
# with Advantage Air controllers. The controller tablet itself adds ~5 W.
MODELS = [
    {"id": "myair5_small",  "label": "MyAir5 · small ducted (≤8 kW cooling)",   "cool": 2.0, "heat": 2.2, "fan": 0.25},
    {"id": "myair5_medium", "label": "MyAir5 · medium ducted (10–12 kW)",       "cool": 3.0, "heat": 3.3, "fan": 0.30},
    {"id": "myair5_large",  "label": "MyAir5 · large ducted (14–16 kW)",        "cool": 4.3, "heat": 4.6, "fan": 0.40},
    {"id": "myair5_xl",     "label": "MyAir5 · XL ducted (18–20 kW)",           "cool": 5.5, "heat": 5.8, "fan": 0.50},
    {"id": "myair3_medium", "label": "MyAir3 / MyPlace · medium ducted",        "cool": 3.0, "heat": 3.3, "fan": 0.30},
    {"id": "ezone_small",   "label": "e-zone · small ducted (≤8 kW)",           "cool": 2.0, "heat": 2.2, "fan": 0.25},
    {"id": "custom",        "label": "Custom rated input…",                     "cool": 3.0, "heat": 3.3, "fan": 0.30},
]


def model_spec() -> Dict[str, Any]:
    mid = config.get("model", "myair5_medium")
    spec = next((m for m in MODELS if m["id"] == mid), MODELS[1])
    if mid == "custom":
        kw = float(config.get("customKw", 3.0) or 3.0)
        spec = dict(spec, cool=kw, heat=kw * 1.1, fan=max(0.1, kw * 0.1))
    return spec


def estimate_kw(ac: Dict[str, Any], spec: Dict[str, Any]) -> float:
    """Estimate instantaneous electrical draw from a system snapshot.
    Accepts live state (fields under "info") or log rows (flat fields).
    Accounts for mode (cool/heat/dry/vent/auto) and fan strength."""
    info = ac.get("info") or ac
    if info.get("state") != "on":
        return 0.005  # controller + standby
    zs = list((ac.get("zones") or {}).values())
    if not zs:
        return 0.005
    open_frac = sum(1 for z in zs if z.get("state") == "open" or z.get("open") == 1) / len(zs)
    mode = info.get("mode", "cool")
    fan_factor = {"low": 0.72, "medium": 0.88, "high": 1.0, "autoAA": 0.85}.get(info.get("fan", "medium"), 0.88)
    if mode == "vent":
        return 0.005 + spec["fan"] * (0.4 + 0.6 * open_frac) * fan_factor
    default_target = info.get("setTemp") or info.get("set") or 24
    deltas = [abs(float(z.get("measuredTemp") or z.get("m") or 0) - float(z.get("setTemp") or z.get("s") or default_target))
              for z in zs if (z.get("state") == "open" or z.get("open") == 1) and (z.get("measuredTemp") or z.get("m") or 0) > 0]
    load = min(1.0, 0.35 + 0.13 * (sum(deltas) / len(deltas) if deltas else 2.0))
    duty = (open_frac ** 0.8) * load
    if open_frac == 0:
        duty = 0.12
    if mode == "heat":
        rated = spec["heat"]
    elif mode == "dry":
        rated = spec["cool"] * 0.55   # dehumidify runs lighter than full cooling
    elif mode == "auto":
        rated = (spec["cool"] + spec["heat"]) / 2
    else:
        rated = spec["cool"]
    return 0.005 + rated * duty * fan_factor


def integrate(rows: List[Dict[str, Any]], spec: Dict[str, Any], hourly: bool):
    """Trapezoidal integration of estimated power over samples.
    Returns (kwh, buckets, day_map, zone_energy, cost_info).
    - kwh is the AC's estimated consumption; cost uses grid import = max(0, draw − solar)
      priced at the time-of-use rate effective at each interval's midpoint.
    - zone_energy splits each interval's energy evenly across the rooms open during it.
    - cost_info: {total, byDay, zoneCost, solarKwh, solarUsedKwh}."""
    kwh = 0.0
    buckets: Dict[int, Dict[str, Any]] = {}
    day_map: Dict[str, float] = {}
    day_cost: Dict[str, float] = {}
    zone_kwh: Dict[str, float] = {}
    zone_cost: Dict[str, float] = {}
    zone_buckets: Dict[str, Dict[int, float]] = {}
    zone_cost_buckets: Dict[str, Dict[int, float]] = {}
    total_cost = solar_kwh = solar_used = solar_saved = 0.0
    prev_t, prev_kw, prev_open, prev_solar = None, None, [], 0.0
    for r in rows:
        ac = next(iter((r.get("ac") or {}).values()), None)
        if not ac:
            continue
        kw = estimate_kw(ac, spec)
        sw = float(r.get("solar") or 0) / 1000.0
        info = ac.get("info") or ac
        on = 1 if info.get("state") == "on" else 0
        open_ids = [zid for zid, z in (ac.get("zones") or {}).items()
                    if z.get("open") == 1 or z.get("state") == "open"]
        if prev_t is not None:
            dt = min(r["t"] - prev_t, 180)
            if dt > 0:
                mid = (prev_t + r["t"]) / 2.0
                rate, _period = rate_at(mid)
                avg_kw = (prev_kw + kw) / 2.0
                avg_solar = (prev_solar + sw) / 2.0
                e = avg_kw * dt / 3600.0
                grid_e = max(0.0, avg_kw - avg_solar) * dt / 3600.0
                c = grid_e * rate
                kwh += e
                total_cost += c
                solar_kwh += avg_solar * dt / 3600.0
                used_now = min(avg_kw, avg_solar) * dt / 3600.0
                solar_used += used_now
                solar_saved += used_now * rate   # money the solar offset avoided
                day = datetime.fromtimestamp(r["t"]).date().isoformat()
                day_map[day] = day_map.get(day, 0.0) + e
                day_cost[day] = day_cost.get(day, 0.0) + c
                if hourly:
                    key = int(r["t"] // 3600 * 3600)
                    label = datetime.fromtimestamp(key).strftime("%H:%M")
                else:
                    key = int(datetime.fromtimestamp(r["t"]).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
                    label = datetime.fromtimestamp(key).strftime("%d %b")
                b = buckets.setdefault(key, {"label": label, "t": key, "kwh": 0.0, "cost": 0.0,
                                             "on": 0, "n": 0, "solar": 0.0, "solarUsed": 0.0, "solarSaved": 0.0})
                b["kwh"] += e
                b["cost"] += c
                b["on"] += on
                b["n"] += 1
                b["solar"] += avg_solar * dt / 3600.0
                b["solarUsed"] += used_now
                b["solarSaved"] += used_now * rate
                if prev_open:
                    share = e / len(prev_open)
                    cshare = c / len(prev_open)
                    for zid in prev_open:
                        zone_kwh[zid] = zone_kwh.get(zid, 0.0) + share
                        zone_cost[zid] = zone_cost.get(zid, 0.0) + cshare
                        zb = zone_buckets.setdefault(zid, {})
                        zb[key] = zb.get(key, 0.0) + share
                        zcb = zone_cost_buckets.setdefault(zid, {})
                        zcb[key] = zcb.get(key, 0.0) + cshare
        prev_t, prev_kw, prev_open, prev_solar = r["t"], kw, open_ids, sw
    return (kwh, buckets, day_map,
            {"kwh": zone_kwh, "buckets": zone_buckets, "cost": zone_cost,
             "costBuckets": zone_cost_buckets},
            {"total": total_cost, "byDay": day_cost, "solarKwh": solar_kwh,
             "solarUsedKwh": solar_used, "solarSaved": solar_saved})


def _cfg_sig() -> str:
    """Signature of every config key that changes cost math — cache invalidator."""
    keys = ("model", "customKw", "rate", "rateSet", "tariffMode", "tou")
    return json.dumps({k: config.get(k) for k in keys}, sort_keys=True)


# Integration results are cached briefly per range so dashboard timeframe
# rotation and 7d/30d switching don't re-integrate tens of thousands of rows.
_COST_CACHE: Dict[str, Any] = {}
_DAYMAP_CACHE: Dict[str, Any] = {"t": 0.0, "sig": "", "data": None}


def _cost_compute(hours: float, date: Optional[str]):
    key = f"{hours}|{date}|{_cfg_sig()}"
    hit = _COST_CACHE.get(key)
    if hit and now() - hit[0] < 30:
        return hit[1]
    rows = read_history(hours, 100000, date)
    hourly = bool(date) or hours <= 48
    res = integrate(rows, model_spec(), hourly)
    _COST_CACHE[key] = (now(), res)
    while len(_COST_CACHE) > 12:
        _COST_CACHE.pop(next(iter(_COST_CACHE)))
    return res


def day_energy_map(days: int = 15):
    """(kwh_by_day, cost_by_day) — cost is TOU- and solar-aware. Cached 60s."""
    sig = _cfg_sig()
    if _DAYMAP_CACHE["data"] and _DAYMAP_CACHE["sig"] == sig and now() - _DAYMAP_CACHE["t"] < 60:
        return _DAYMAP_CACHE["data"]
    spec = model_spec()
    rows = read_history(24 * days, 200000)
    _, _, dm, _, ci = integrate(rows, spec, False)
    out = (dm, ci["byDay"])
    _DAYMAP_CACHE.update(t=now(), sig=sig, data=out)
    return out


@app.get("/api/cost")
async def api_cost(hours: float = 24, date: Optional[str] = None):
    spec = model_spec()
    rate, period = rate_at(now())
    # heavy integration runs in a worker thread — never blocks the event loop
    # (polling / WebSocket / automations keep ticking while Insights loads)
    kwh, buckets, by_day, zone_energy, ci = await asyncio.to_thread(_cost_compute, hours, date)
    hourly = bool(date) or hours <= 48
    series = [{"label": b["label"], "t": b["t"], "kwh": round(b["kwh"], 3),
               "cost": round(b["cost"], 2),
               "solarKwh": round(b.get("solar", 0.0), 3),
               "solarUsed": round(b.get("solarUsed", 0.0), 3),
               "solarSaved": round(b.get("solarSaved", 0.0), 3),
               "onFrac": round(b["on"] / b["n"], 2) if b["n"] else 0}
              for _, b in sorted(buckets.items())]
    bucket_keys = sorted(buckets.keys())
    rooms = {
        zid: {
            "kwh": round(zk, 3), "cost": round(zone_energy["cost"].get(zid, 0.0), 2),
            # TOU-aware per-bucket cost (same math as the room totals), not kWh × current rate
            "series": [{"t": k, "cost": round(zone_energy["costBuckets"].get(zid, {}).get(k, 0.0), 3)}
                       for k in bucket_keys],
        }
        for zid, zk in zone_energy["kwh"].items()
    }
    # historical comparison (independent of selected range) — kWh AND cost
    dm, dc = await asyncio.to_thread(day_energy_map, 15)
    today = datetime.now().date()
    yest = today - timedelta(days=1)
    t_kwh = dm.get(today.isoformat(), 0.0)
    y_kwh = dm.get(yest.isoformat(), 0.0)
    t_cost = dc.get(today.isoformat(), 0.0)
    y_cost = dc.get(yest.isoformat(), 0.0)
    week = sum(v for d, v in dm.items() if (today - datetime.fromisoformat(d).date()).days < 7)
    lastweek = sum(v for d, v in dm.items() if 7 <= (today - datetime.fromisoformat(d).date()).days < 14)
    week_cost = sum(v for d, v in dc.items() if (today - datetime.fromisoformat(d).date()).days < 7)
    lastweek_cost = sum(v for d, v in dc.items() if 7 <= (today - datetime.fromisoformat(d).date()).days < 14)
    earliest = min((datetime.fromisoformat(d).date() for d in dm), default=today)
    week_available = (today - earliest).days >= 7
    def pct(cur, prev):
        return round((cur - prev) / prev * 100, 1) if prev > 0.01 else None
    live_ac = next(iter((RT.state.get("aircons") or {}).values()), None)
    current_w = round(estimate_kw(live_ac, spec) * 1000) if live_ac else 0
    sw = solar_w()
    # daily supply charge applies once per calendar day covered by the range
    supply = float((config.get("tou") or {}).get("supply", 0) or 0) if config.get("tariffMode") == "tou" else 0.0
    n_days = len(by_day) if not hourly else (1 if by_day else 0)
    supply_cost = round(supply * n_days, 2)
    return {
        "rate": rate, "period": period, "tariff": tariff_summary(), "rateSet": rate_set(),
        "kwh": round(kwh, 3), "cost": round(ci["total"], 2),
        "supplyCost": supply_cost,
        "currentW": current_w, "model": config.get("model", "myair5_medium"),
        "customKw": config.get("customKw", 3.0),
        "models": [{"id": m["id"], "label": m["label"]} for m in MODELS],
        "solar": {"enabled": bool((config.get("solar") or {}).get("enabled")),
                  "ok": RT.solar.get("ok", False), "w": round(sw),
                  "kwh": round(ci["solarKwh"], 3), "usedKwh": round(ci["solarUsedKwh"], 3),
                  "saved": round(ci.get("solarSaved", 0.0), 2),
                  "coverage": round(min(1.0, ci["solarUsedKwh"] / kwh) * 100) if kwh > 0.01 else 0,
                  # instantaneous coverage — the range "coverage" above averages in
                  # night-time grid runtime, so it reads ~0% even when solar is
                  # fully covering the draw RIGHT NOW. null when AC is off/idle.
                  "liveCoverage": round(min(1.0, sw * 1000.0 / current_w) * 100)
                                  if current_w > 10 and RT.solar.get("ok") else None},
        "days": [{"date": d, "kwh": round(v, 3), "cost": round(ci["byDay"].get(d, 0.0), 2)}
                 for d, v in sorted(by_day.items())],
        "series": series, "hourly": hourly, "rooms": rooms,
        "hours": hours, "date": date,
        "todayCost": round(t_cost, 2), "todayKwh": round(t_kwh, 3),
        "compare": {
            "todayKwh": round(t_kwh, 2), "yesterdayKwh": round(y_kwh, 2),
            "todayCost": round(t_cost, 2), "yesterdayCost": round(y_cost, 2),
            "todayVsYesterday": pct(t_kwh, y_kwh),
            "weekKwh": round(week, 2), "lastWeekKwh": round(lastweek, 2),
            "weekCost": round(week_cost, 2), "lastWeekCost": round(lastweek_cost, 2),
            "weekVsLastWeek": pct(week, lastweek) if week_available else None,
            "weekAvailable": week_available,
        },
        "budget": {"daily": float(config.get("budgetDaily", 0) or 0),
                   "action": config.get("budgetAction", "escalate"),
                   "spent": RT.budget_info.get("spent", round(t_cost, 2)), "stage": RT.budget_stage,
                   "rooms": RT.budget_info.get("rooms", {}),
                   "pinGeneral": bool(config.get("pinBudget")), "pinRooms": bool(config.get("pinRooms"))},
    }


def pin_hash(pin: str) -> str:
    return hashlib.sha256(("betterair:" + str(pin)).encode()).hexdigest()


def pin_ok(scope: str, pin: Any) -> bool:
    stored = config.get("pinBudget" if scope == "general" else "pinRooms", "")
    if not stored:
        return True
    return pin_hash(pin or "") == stored


async def budget_loop() -> None:
    """Daily spend guard (general) + per-room budgets running simultaneously.
    General: warn / restrict to Low / escalate warn->low->off.
    Room: at warn% switch the room to airflow control, step airflow down in 5%
    increments as spend climbs to 100%, then close + lock the room until override."""
    while True:
        await asyncio.sleep(AUTOMATION_TICK)
        try:
            budget = float(config.get("budgetDaily", 0) or 0)
            action = config.get("budgetAction", "escalate")
            room_budgets = config.get("roomBudgets") or {}
            today = date.today().isoformat()
            if RT.budget_day != today:
                RT.budget_day = today
                RT.budget_stage = 0
                for zid, st in list(room_budget_state.items()):
                    if st.get("day") != today:
                        room_budget_state[zid] = {"day": today, "stage": 0, "locked": False,
                                                  "airflow": None, "override": False}
                save_json(RBS_F, room_budget_state)
            if not RT.state.get("aircons"):
                continue
            rows = read_history(24, 100000, today)
            _, _, _, ze, ci = integrate(rows, model_spec(), True)
            spent = ci["total"]
            # ---- general budget ----
            if budget > 0:
                if action == "warn":
                    thresholds = [(1.0, 1)]
                elif action == "low":
                    thresholds = [(1.0, 2)]
                else:
                    thresholds = [(1.0, 1), (1.2, 2), (1.5, 3)]
                stage = 0
                for mult, st in thresholds:
                    if spent >= budget * mult:
                        stage = st
                if stage > RT.budget_stage:
                    RT.budget_stage = stage
                    if stage >= 2:
                        await apply_change({"ac1": {"info": {"fan": "low"}}}, source="budget")
                    if stage >= 3:
                        await apply_change({"ac1": {"info": {"state": "off"}}}, source="budget")
            elif RT.budget_stage:
                RT.budget_stage = 0
            # ---- per-room budgets ----
            ac_id, ac = primary_ac() or (None, None)
            zones = (ac or {}).get("zones") or {}
            room_info: Dict[str, Any] = {}
            for zid, rb in room_budgets.items():
                daily = float(rb.get("daily", 0) or 0)
                z = zones.get(zid)
                if daily <= 0 or not z:
                    continue
                st = room_budget_state.setdefault(zid, {"day": today, "stage": 0, "locked": False,
                                                        "airflow": None, "override": False})
                if st.get("day") != today:
                    st.update(day=today, stage=0, locked=False, airflow=None, override=False)
                zspent = ze["cost"].get(zid, 0.0)
                pct = zspent / daily * 100.0
                warn = float(rb.get("warn", 70) or 70)
                name = z.get("name", zid)
                if st.get("override"):
                    room_info[zid] = {"spent": round(zspent, 2), "daily": daily, "pct": round(pct),
                                      "stage": st.get("stage", 0), "locked": False, "override": True}
                    continue
                if pct >= warn and st.get("stage", 0) == 0 and z.get("state") == "open":
                    st["stage"] = 1
                    st["airflow"] = int(z.get("value", 100) or 100)
                    await broadcast({"type": "roombudget", "payload": {
                        "zone": zid, "name": name, "event": "warn", "spent": round(zspent, 2),
                        "daily": daily, "pct": round(pct), "warn": warn}})
                    await log_activity(f"{name} budget at {round(pct)}% — switching to airflow control", "Budget guard")
                if st.get("stage", 0) >= 1 and z.get("state") == "open":
                    base = st.get("airflow") or 100
                    frac = min(1.0, max(0.0, (pct - warn) / max(1.0, 100.0 - warn)))
                    target = max(5, int(round((base - (base - 5) * frac) / 5.0)) * 5)
                    cur = int(z.get("value", 100) or 100)
                    if pct >= 100 and cur <= 5:
                        st["stage"] = 3
                        st["locked"] = True
                        await apply_change({ac_id: {"zones": {zid: {"state": "close"}}}}, source="budget")
                        await broadcast({"type": "roombudget", "payload": {
                            "zone": zid, "name": name, "event": "off", "spent": round(zspent, 2),
                            "daily": daily, "pct": round(pct)}})
                        await log_activity(f"{name} closed — room budget reached (${zspent:.2f} of ${daily:.2f})", "Budget guard")
                    elif target < cur:
                        # Airflow-mode enforcement per user request: damper commands take
                        # over from set-temperature control while the budget is exceeded.
                        st["stage"] = max(st.get("stage", 0), 2)
                        await apply_change({ac_id: {"zones": {zid: {"value": target}}}}, source="budget")
                room_info[zid] = {"spent": round(zspent, 2), "daily": daily, "pct": round(pct),
                                  "stage": st.get("stage", 0), "locked": bool(st.get("locked")),
                                  "airflow": st.get("airflow"), "override": bool(st.get("override"))}
            save_json(RBS_F, room_budget_state)
            RT.budget_info = {"spent": round(spent, 2), "rooms": room_info}
            await broadcast({"type": "budget", "payload": {
                "spent": round(spent, 2), "budget": budget, "stage": RT.budget_stage,
                "action": action, "rooms": room_info}})
        except Exception:
            continue


@app.get("/api/geolocate")
async def api_geolocate():
    """Approximate location from the tablet's public IP (one-off convenience)."""
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get("http://ip-api.com/json/?fields=status,lat,lon,city", timeout=6.0)
            d = r.json()
        if d.get("status") == "success":
            return {"ok": True, "lat": d["lat"], "lon": d["lon"],
                    "source": "ip", "place": d.get("city", "")}
    except Exception:
        pass
    return {"ok": False}


# ---------------------------------------------------------------------------
# Cool-down / heat-up rates from the minute logs (Insights + pre-conditioning)
# ---------------------------------------------------------------------------

def compute_cool_rates(days: int = 14) -> Dict[str, Any]:
    """Cool-down / heat-up rates from whole conditioning sessions.

    Minute-to-minute deltas of a quantised sensor (0.1° steps) are dominated by
    rounding noise — their median is the noise floor (~0.1°/min), NOT the real
    rate. Instead we group consecutive qualifying minutes into sessions and fit
    a least-squares slope over each whole session, which averages the noise out.
    Sessions end once the room reaches its target (the plateau would flatten the
    slope). Per-fan rates are kept too, for cost-effective fan selection.
    """
    if RT.cool_cache["data"] and now() - RT.cool_cache["t"] < 600:
        return RT.cool_cache["data"]
    rows = read_history(24 * days, 400000)
    runs: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    open_run: Dict[str, Dict[str, Any]] = {}
    prev_t: Optional[float] = None

    def close_run(zid: str) -> None:
        run = open_run.pop(zid, None)
        if run:
            runs.setdefault(zid, {}).setdefault(run["key"], []).append(run)

    for r in rows:
        ac = next(iter((r.get("ac") or {}).values()), None)
        if not ac:
            for zid in list(open_run):
                close_run(zid)
            prev_t = None
            continue
        info = ac.get("info") or ac
        on = info.get("state") == "on"
        mode = info.get("mode")
        key = "cool" if mode in ("cool", "dry") else "heat" if mode == "heat" else None
        fan = info.get("fan") or "medium"
        gap_ok = prev_t is not None and 30 <= r["t"] - prev_t <= 150
        for zid, z in (ac.get("zones") or {}).items():
            m = float(z.get("m") or 0)
            s = float(z.get("s") or info.get("set") or info.get("setTemp") or 24)
            # still travelling toward the target? (plateau at target ends the run)
            travelling = (m > s + 0.2) if key == "cool" else (m < s - 0.2)
            qualifies = bool(on and key and z.get("open") == 1 and m > 0 and travelling)
            run = open_run.get(zid)
            if qualifies:
                if run and run["key"] == key and gap_ok and r["t"] - run["pts"][-1][0] <= 150:
                    run["pts"].append((r["t"], m))
                    run["fans"][fan] = run["fans"].get(fan, 0) + 1
                else:
                    close_run(zid)
                    open_run[zid] = {"key": key, "pts": [(r["t"], m)], "fans": {fan: 1}}
            elif run:
                close_run(zid)
        prev_t = r["t"]
    for zid in list(open_run):
        close_run(zid)

    out: Dict[str, Any] = {"zones": {}, "days": days}
    for zid, modes in runs.items():
        entry: Dict[str, Any] = {}
        for key, rlist in modes.items():
            samples: List[tuple] = []          # (minutes, rate) per session
            fan_samples: Dict[str, List[tuple]] = {}
            total_min = 0.0
            for run in rlist:
                pts = run["pts"]
                mins = (pts[-1][0] - pts[0][0]) / 60.0
                if mins < 5 or len(pts) < 5:
                    continue
                t0 = pts[0][0]
                xs = [(t - t0) / 60.0 for t, _ in pts]
                ys = [m for _, m in pts]
                n = len(pts)
                mx, my = sum(xs) / n, sum(ys) / n
                den = sum((x - mx) ** 2 for x in xs)
                if den <= 0:
                    continue
                slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den
                rate = -slope if key == "cool" else slope
                if rate <= 0.005:
                    continue
                total_min += mins
                samples.append((mins, rate))
                dom_fan = max(run["fans"], key=run["fans"].get)
                fan_samples.setdefault(dom_fan, []).append((mins, rate))
            if not samples:
                continue
            # minutes-weighted median of session rates
            samples.sort(key=lambda x: x[1])
            tot = sum(x[0] for x in samples)
            acc, med = 0.0, samples[-1][1]
            for mins, rate in samples:
                acc += mins
                if acc >= tot / 2:
                    med = rate
                    break
            fans: Dict[str, Any] = {}
            for fan, fl in fan_samples.items():
                fm = sum(x[0] for x in fl)
                if fm >= 8:
                    fans[fan] = {"rate": round(sum(x[0] * x[1] for x in fl) / fm, 3),
                                 "minutes": round(fm)}
            entry[key] = {"rate": round(med, 3), "minutes": round(total_min),
                          "sessions": len(samples),
                          "sufficient": total_min >= 20 and len(samples) >= 3,
                          "fans": fans}
        if entry:
            out["zones"][zid] = entry
    cooled = [(zid, e["cool"]["rate"]) for zid, e in out["zones"].items()
              if e.get("cool", {}).get("sufficient")]
    if cooled:
        out["fastest"] = max(cooled, key=lambda x: x[1])[0]
        out["slowest"] = min(cooled, key=lambda x: x[1])[0]
    RT.cool_cache.update(t=now(), data=out)
    return out


# Fan speed vs conditioning speed, used when a fan has no logged data of its own.
FAN_RATE_FACTOR = {"low": 0.72, "medium": 1.0, "high": 1.3}


def reach_fan_rate(rinfo: Dict[str, Any], fan: str) -> float:
    """°C/min for a room at a given fan — logged per-fan rate when available,
    otherwise the overall rate scaled by the typical fan factor."""
    f = (rinfo.get("fans") or {}).get(fan)
    if f and f.get("minutes", 0) >= 8:
        return max(0.005, float(f["rate"]))
    return max(0.005, float(rinfo.get("rate", 0.1)) * FAN_RATE_FACTOR.get(fan, 1.0))


@app.get("/api/coolrates")
async def api_coolrates():
    return compute_cool_rates()


# ---------------------------------------------------------------------------
# "Reach X° by Y time" — picks the cheapest fan that still makes the deadline,
# sets the turn-on delay, and schedules the rooms (others close).
# ---------------------------------------------------------------------------

def reach_active() -> Dict[str, Any]:
    return precool_state.setdefault("reach", {})


@app.get("/api/reach")
async def api_reach_get():
    jobs = reach_active()
    return {"job": next(iter(jobs.values()), None)}


@app.delete("/api/reach/{rid}")
async def api_reach_delete(rid: str):
    job = reach_active().pop(rid, None)
    save_json(PRECOOL_F, precool_state)
    if job and not job.get("started"):
        pa = primary_ac()
        if pa:
            ac_id, ac = pa
            if (ac.get("info") or {}).get("state") != "on":
                await apply_change({ac_id: {"info": {"countDownToOn": 0}}}, source="reach")
    return {"ok": True}


@app.post("/api/reach")
async def api_reach(request: Request):
    body = await request.json()
    try:
        temp = float(body.get("temp", 22))
    except Exception:
        return JSONResponse({"ok": False, "error": "bad temp"}, status_code=400)
    by = str(body.get("by", "22:00"))
    zids = [str(z) for z in (body.get("zones") or [])]
    pa = primary_ac()
    if not pa:
        return JSONResponse({"ok": False, "error": "no-controller"}, status_code=400)
    ac_id, ac = pa
    zones = ac.get("zones") or {}
    info = ac.get("info") or {}
    zids = [z for z in zids if z in zones and zones[z].get("type", 0) != 0]
    if not zids:
        return JSONResponse({"ok": False, "error": "no-rooms"}, status_code=400)
    rates = compute_cool_rates()
    by_m = _hhmm(by)
    by_dt = datetime.now().replace(hour=by_m // 60, minute=by_m % 60, second=0, microsecond=0)
    by_ts = by_dt.timestamp()
    if by_ts <= now() + 60:
        by_ts += 86400
    avail = (by_ts - now()) / 60.0
    cur0 = float(zones[zids[0]].get("measuredTemp") or 0)
    mode = "cool" if temp < cur0 else "heat"
    gaps: Dict[str, float] = {}
    rinfos: Dict[str, Dict[str, Any]] = {}
    for zid in zids:
        z = zones[zid]
        cur = float(z.get("measuredTemp") or 0)
        if cur <= 0:
            return JSONResponse({"ok": False, "error": "no-sensor", "name": zone_display(zid)}, status_code=400)
        rinfo = (rates.get("zones", {}).get(zid) or {}).get(mode) or {}
        if not rinfo.get("sufficient"):
            return JSONResponse({"ok": False, "error": "no-data", "name": zone_display(zid)}, status_code=400)
        rinfos[zid] = rinfo
        gap = (cur - temp) if mode == "cool" else (temp - cur)
        gaps[zid] = max(0.0, gap)
    BUFFER = 3.0
    chosen = None
    for fan in ("low", "medium", "high"):
        need = max(gaps[z] / reach_fan_rate(rinfos[z], fan) for z in zids)
        if need + BUFFER <= avail:
            chosen = (fan, need)
            break
    if not chosen:
        need_high = max(gaps[z] / reach_fan_rate(rinfos[z], "high") for z in zids)
        return JSONResponse({"ok": False, "error": "not-enough-time",
                             "neededMin": math.ceil(need_high),
                             "availableMin": max(0, math.floor(avail))}, status_code=400)
    fan, need = chosen
    delay = max(0, round(avail - need - BUFFER))
    job = {"id": "r" + uuid.uuid4().hex[:8], "zones": zids, "temp": temp, "by": by,
           "byTs": by_ts, "mode": mode, "fan": fan, "created": now(),
           "started": False, "done": False, "notified": False}
    precool_state["reach"] = {job["id"]: job}   # one active reach job at a time
    save_json(PRECOOL_F, precool_state)
    if delay > 0 and info.get("state") != "on":
        await apply_change({ac_id: {"info": {"countDownToOn": delay}}}, source="reach")
    await broadcast({"type": "precool", "payload": {
        "event": "scheduled", "name": f"Reach {temp:g}°", "by": by}})
    return {"ok": True, "id": job["id"], "fan": fan, "mode": mode, "delayMin": delay,
            "neededMin": round(need, 1), "by": by}


# ---------------------------------------------------------------------------
# Pre-cool / pre-heat scheduling ("Bedroom at 22° by 10pm")
# ---------------------------------------------------------------------------

def precool_jobs() -> List[Dict[str, Any]]:
    jobs = []
    for aid, rule in automations["automations"].items():
        pc = rule.get("precool") or {}
        if rule.get("enabled", True) and pc.get("enabled"):
            jobs.append(dict(pc, key=f"a:{aid}", name=rule.get("name", "Automation"), daily=True))
    for pid, pc in (precool_state.get("scenes") or {}).items():
        if pid in presets["presets"]:
            jobs.append(dict(pc, key=f"s:{pid}", name=pc.get("name", "Scene"), daily=False))
    return jobs


async def precool_loop() -> None:
    while True:
        await asyncio.sleep(20)
        try:
            if not RT.state.get("aircons"):
                continue
            ac_id, ac = primary_ac() or (None, None)
            zones = (ac or {}).get("zones") or {}
            info = (ac or {}).get("info") or {}
            rates = compute_cool_rates()
            today = date.today().isoformat()
            jobs = precool_jobs()
            active_keys = {j["key"] for j in jobs}
            for k in list(precool_state.get("jobs", {})):
                if k not in active_keys:
                    precool_state["jobs"].pop(k, None)
            for job in jobs:
                key = job["key"]
                st = precool_state.setdefault("jobs", {}).setdefault(key, {})
                if st.get("day") != today:
                    st.clear()
                    st.update(day=today, started=False, done=False, notified=False)
                if st.get("done"):
                    continue
                zid = job.get("zone")
                z = zones.get(zid)
                if not z or z.get("type", 0) == 0:
                    continue
                mode = job.get("mode", "cool")
                target = float(job.get("temp", 22))
                cur = float(z.get("measuredTemp") or 0)
                if cur <= 0:
                    continue
                rinfo = (rates.get("zones", {}).get(zid) or {}).get(mode) or {}
                if not rinfo.get("sufficient"):
                    if not st.get("notified"):
                        st["notified"] = True
                        await broadcast({"type": "precool", "payload": {
                            "event": "nodata", "name": job.get("name"), "zone": zid,
                            "name2": zone_display(zid)}})
                    continue
                rate = float(rinfo["rate"])  # °C per minute
                by = _hhmm(job.get("by", "22:00"))
                by_dt = datetime.now().replace(hour=by // 60, minute=by % 60, second=0, microsecond=0)
                by_ts = by_dt.timestamp()
                if by_ts < now() - 60:
                    if job.get("daily"):
                        by_ts += 86400
                    else:
                        # one-shot scene whose target time already passed today
                        if st.get("started"):
                            pass
                        else:
                            precool_state.get("scenes", {}).pop(key.split(":", 1)[1], None)
                            save_json(PRECOOL_F, precool_state)
                            continue
                gap = (cur - target) if mode == "cool" else (target - cur)
                needed_min = max(0.0, gap / max(rate, 0.005))
                start_at = by_ts - needed_min * 60
                st.update(startAt=start_at, neededMin=round(needed_min, 1), rate=rate,
                          zone=zid, temp=target, by=job.get("by"), mode=mode, name=job.get("name"))
                if not st.get("started") and now() >= start_at:
                    st["started"] = True
                    payload: Dict[str, Any] = {ac_id: {
                        "info": {"state": "on", "mode": mode},
                        "zones": {zid: {"state": "open", "setTemp": target}}}}
                    if job.get("fan"):
                        payload[ac_id]["info"]["fan"] = job["fan"]
                    if z.get("number") == info.get("myZone"):
                        payload[ac_id]["info"]["setTemp"] = target
                    await apply_change(payload, source="precool")
                    await broadcast({"type": "precool", "payload": {
                        "event": "start", "name": job.get("name"), "zone": zid,
                        "name2": zone_display(zid), "temp": target, "by": job.get("by"),
                        "neededMin": round(needed_min)}})
                if st.get("started"):
                    reached = cur <= target + 0.3 if mode == "cool" else cur >= target - 0.3
                    if reached:
                        st["done"] = True
                        await broadcast({"type": "precool", "payload": {
                            "event": "ready", "name": job.get("name"), "zone": zid,
                            "name2": zone_display(zid), "temp": target}})
                        if not job.get("daily"):
                            precool_state.get("scenes", {}).pop(key.split(":", 1)[1], None)
            # ---- "Reach X° by Y" jobs (multi-room, auto fan) ----
            for rid, job in list(reach_active().items()):
                if job.get("done"):
                    continue
                zids = [z for z in job.get("zones", []) if z in zones and zones[z].get("type", 0) != 0]
                if not zids:
                    reach_active().pop(rid, None)
                    continue
                mode = job.get("mode", "cool")
                target = float(job.get("temp", 22))
                fan = job.get("fan", "medium")
                by_ts = float(job.get("byTs", 0))
                rinfos, gaps, missing = {}, {}, False
                for zid in zids:
                    cur = float(zones[zid].get("measuredTemp") or 0)
                    rinfo = (rates.get("zones", {}).get(zid) or {}).get(mode) or {}
                    if cur <= 0 or not rinfo.get("sufficient"):
                        missing = True
                        break
                    rinfos[zid] = rinfo
                    gaps[zid] = max(0.0, (cur - target) if mode == "cool" else (target - cur))
                if missing:
                    if not job.get("notified"):
                        job["notified"] = True
                        await broadcast({"type": "precool", "payload": {
                            "event": "nodata", "name": f"Reach {target:g}°", "zone": zids[0],
                            "name2": zone_display(zids[0])}})
                    continue
                need = max(gaps[z] / reach_fan_rate(rinfos[z], fan) for z in zids)
                start_at = by_ts - need * 60 - 180   # 3-min safety buffer
                job.update(startAt=start_at, neededMin=round(need, 1))
                if not job.get("started") and now() >= start_at:
                    job["started"] = True
                    zp: Dict[str, Any] = {}
                    for zid in zones:
                        zp[zid] = {"state": "open" if zid in zids else "close"}
                    for zid in zids:
                        zp[zid]["setTemp"] = target
                    payload = {ac_id: {"info": {"state": "on", "mode": mode, "fan": fan}, "zones": zp}}
                    # follow a selected room's sensor (main room may have been closed)
                    main_id = next((z for z in zones if zones[z].get("number") == info.get("myZone")), None)
                    if main_id not in zids:
                        payload[ac_id]["info"]["myZone"] = zones[zids[0]].get("number")
                        payload[ac_id]["info"]["setTemp"] = target
                    elif main_id:
                        payload[ac_id]["info"]["setTemp"] = target
                    await apply_change(payload, source="reach")
                    await broadcast({"type": "precool", "payload": {
                        "event": "start", "name": f"Reach {target:g}°", "zone": zids[0],
                        "name2": ", ".join(zone_display(z) for z in zids),
                        "temp": target, "by": job.get("by"), "neededMin": round(need)}})
                if job.get("started"):
                    reached = all(
                        (float(zones[z].get("measuredTemp") or 99) <= target + 0.3) if mode == "cool"
                        else (float(zones[z].get("measuredTemp") or 0) >= target - 0.3)
                        for z in zids)
                    if reached:
                        job["done"] = True
                        await broadcast({"type": "precool", "payload": {
                            "event": "ready", "name": f"Reach {target:g}°", "zone": zids[0],
                            "name2": ", ".join(zone_display(z) for z in zids), "temp": target}})
                        reach_active().pop(rid, None)
                elif now() > by_ts + 1800:
                    reach_active().pop(rid, None)   # deadline long passed, never started
            save_json(PRECOOL_F, precool_state)
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Monthly report card (previous month, available for the first 3 days)
# ---------------------------------------------------------------------------

def read_month(month: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for folder in (LOGS, LOGS / "archive"):
        for f in sorted(folder.glob(f"temps-{month}-*.jsonl")):
            try:
                with open(f, "r", encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            rows.append(json.loads(line))
                        except Exception:
                            continue
            except Exception:
                continue
    rows.sort(key=lambda r: r.get("t", 0))
    return rows


def generate_report(month: str) -> Optional[Dict[str, Any]]:
    rows = read_month(month)
    if len(rows) < 60:
        return None
    spec = model_spec()
    kwh, buckets, by_day, ze, ci = integrate(rows, spec, False)
    supply = float((config.get("tou") or {}).get("supply", 0) or 0) if config.get("tariffMode") == "tou" else 0.0
    n_days = len(by_day)
    total_cost = ci["total"] + supply * n_days
    rooms = sorted(ze["kwh"].items(), key=lambda kv: -kv[1])
    busiest = rooms[0] if rooms else None
    on_minutes = sum(b["on"] for b in buckets.values())
    peak_day = max(by_day.items(), key=lambda kv: ci["byDay"].get(kv[0], 0)) if by_day else None
    rates = compute_cool_rates()
    window_events = sum(1 for a in activity if "open window" in a.get("text", "")
                        and datetime.fromtimestamp(a["t"]).strftime("%Y-%m") == month)
    budget = float(config.get("budgetDaily", 0) or 0)
    exceed_days = sum(1 for d, c in ci["byDay"].items() if budget > 0 and c > budget) if budget else 0
    coverage = round(min(1.0, ci["solarUsedKwh"] / kwh) * 100) if kwh > 0.01 else 0
    tips: List[str] = []
    if coverage >= 15:
        tips.append(f"Solar covered {coverage}% of your aircon's energy — run cooling midday to lean on it more.")
    if busiest and kwh > 0.01 and busiest[1] / kwh > 0.35:
        tips.append(f"{zone_display(busiest[0])} used {round(busiest[1] / kwh * 100)}% of the energy — a room budget could keep it in check.")
    if rates.get("fastest"):
        tips.append(f"{zone_display(rates['fastest'])} cools fastest — pre-cool it just minutes before you need it.")
    if window_events:
        tips.append(f"The window guard closed rooms {window_events}× after sudden warm-ups — check seals and open windows.")
    if exceed_days:
        tips.append(f"The daily budget was exceeded on {exceed_days} day{'s' if exceed_days > 1 else ''}.")
    if not tips:
        tips.append("Steady month! Keep targets at 24° or higher in summer to trim costs further.")
    d = datetime.strptime(month + "-01", "%Y-%m-%d")
    return {
        "month": month, "label": d.strftime("%B %Y"), "generatedAt": int(now()),
        "kwh": round(kwh, 1), "cost": round(total_cost, 2), "runningCost": round(ci["total"], 2),
        "supplyCost": round(supply * n_days, 2), "days": n_days,
        "avgDaily": round(total_cost / n_days, 2) if n_days else 0,
        "busiest": {"zone": busiest[0], "name": zone_display(busiest[0]),
                    "kwh": round(busiest[1], 1), "cost": round(ze["cost"].get(busiest[0], 0), 2),
                    "share": round(busiest[1] / kwh * 100) if kwh > 0.01 else 0} if busiest else None,
        "rooms": [{"zone": zid, "name": zone_display(zid), "kwh": round(v, 1),
                   "cost": round(ze["cost"].get(zid, 0), 2)} for zid, v in rooms],
        "solar": {"kwh": round(ci["solarKwh"], 1), "usedKwh": round(ci["solarUsedKwh"], 1), "coverage": coverage},
        "runtimeH": round(on_minutes / 60.0, 1),
        "peakDay": {"date": peak_day[0], "cost": round(ci["byDay"].get(peak_day[0], 0), 2)} if peak_day else None,
        "cool": {"fastest": rates.get("fastest"), "slowest": rates.get("slowest"),
                 "fastestName": zone_display(rates["fastest"]) if rates.get("fastest") else None,
                 "slowestName": zone_display(rates["slowest"]) if rates.get("slowest") else None},
        "windowEvents": window_events, "budgetExceedDays": exceed_days, "tips": tips,
    }


def report_available() -> Optional[Dict[str, Any]]:
    """The previous month's report is open for the first 3 days of the month."""
    today = date.today()
    first = today.replace(day=1)
    if (today - first).days >= 3:
        return None
    prev = (first - timedelta(days=1)).strftime("%Y-%m")
    return reports.get(prev)


async def report_loop() -> None:
    while True:
        try:
            prev = (date.today().replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
            if prev not in reports:
                rep = generate_report(prev)
                if rep:
                    reports[prev] = rep
                    save_json(REPORTS_F, reports)
            rep = report_available()
            if rep and RT.report_notified != rep["month"]:
                RT.report_notified = rep["month"]
                await broadcast({"type": "report", "payload": {"month": rep["month"], "label": rep["label"]}})
        except Exception:
            pass
        await asyncio.sleep(300)


@app.get("/api/report")
async def api_report():
    rep = report_available()
    if not rep:
        return {"available": False}
    expires = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=3)
    return {"available": True, "report": rep, "expiresAt": expires.timestamp()}


# ---------------------------------------------------------------------------
# Watchdog: restart stalled loops / recover after client drop-offs
# ---------------------------------------------------------------------------

LOOP_FACTORIES: Dict[str, Any] = {}


async def watchdog_loop() -> None:
    while True:
        await asyncio.sleep(15)
        try:
            for name, factory in LOOP_FACTORIES.items():
                task = RT.tasks.get(name)
                if task is None or task.done():
                    if task is not None:
                        await log_activity(f"Watchdog restarted {name} (loop had stopped)", "Watchdog")
                    RT.tasks[name] = asyncio.create_task(factory())
            stale = RT.connected and not RT.discovering and now() - RT.last_poll > 45
            dropped = RT.had_clients and not RT.clients and now() - RT.last_poll > 20
            # while the controller is unreachable AND every client is gone,
            # "dropped" stays true indefinitely — without a cooldown this
            # logged + restarted polling every 15s all night
            if (stale or dropped) and now() - RT.last_watchdog > 120:
                RT.last_watchdog = now()
                await log_activity("Watchdog reinitialising polling — no fresh data", "Watchdog")
                t = RT.tasks.get("poll")
                if t:
                    t.cancel()
                RT.tasks["poll"] = asyncio.create_task(poll_loop())
                RT.fail_count = 0
                if not RT.discovering:
                    asyncio.create_task(ensure_connection())
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Config backup / restore (+ clean PDF report, pure Python — no dependencies)
# ---------------------------------------------------------------------------

def backup_data(include_logs: bool = False) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "app": "BetterAir", "version": 2, "exportedAt": int(now()),
        "config": config, "presets": presets, "automations": automations,
        "ui": ui_prefs, "roomTimers": room_timers, "trash": trash,
        "reports": reports, "activity": activity[-500:], "precool": precool_state,
        "roomBudgetState": room_budget_state,
    }
    if include_logs:
        logs: Dict[str, List] = {}
        for folder in (LOGS, LOGS / "archive"):
            for f in sorted(folder.glob("temps-*.jsonl")):
                rows = []
                try:
                    with open(f, "r", encoding="utf-8") as fh:
                        for line in fh:
                            try:
                                rows.append(json.loads(line))
                            except Exception:
                                continue
                except Exception:
                    continue
                logs[f.name] = rows
        out["logs"] = logs
    return out


@app.get("/api/backup")
async def api_backup(logs: int = 0):
    data = backup_data(bool(logs))
    return JSONResponse(data, headers={
        "Content-Disposition": f"attachment; filename=betterair-backup-{date.today().isoformat()}.json"})


@app.post("/api/restore")
async def api_restore(request: Request):
    global config, presets, automations, ui_prefs, room_timers, trash, reports, precool_state, room_budget_state
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if body.get("app") != "BetterAir" or "config" not in body:
        return JSONResponse({"ok": False, "error": "not a BetterAir backup"}, status_code=400)
    keep_ip = config.get("device_ip", "")
    config.clear(); config.update(body.get("config") or {})
    if keep_ip:
        config["device_ip"] = keep_ip   # new host keeps its own controller address
    presets.clear(); presets.update(body.get("presets") or {"presets": {}})
    automations.clear(); automations.update(body.get("automations") or {"automations": {}})
    ui_prefs.clear(); ui_prefs.update(body.get("ui") or {"zones": {}})
    room_timers.clear(); room_timers.update(body.get("roomTimers") or {})
    trash.clear(); trash.update(body.get("trash") or {"presets": {}, "automations": {}})
    reports.clear(); reports.update(body.get("reports") or {})
    precool_state.clear(); precool_state.update(body.get("precool") or {"jobs": {}, "scenes": {}})
    room_budget_state.clear(); room_budget_state.update(body.get("roomBudgetState") or {})
    activity.clear(); activity.extend(body.get("activity") or [])
    for path, obj in ((CONFIG_F, config), (PRESETS_F, presets), (AUTOMATIONS_F, automations),
                      (UI_F, ui_prefs), (ROOMTIMERS_F, room_timers), (TRASH_F, trash),
                      (REPORTS_F, reports), (PRECOOL_F, precool_state), (RBS_F, room_budget_state),
                      (ACTIVITY_F, activity)):
        save_json(path, obj)
    for name, rows in (body.get("logs") or {}).items():
        if not name.startswith("temps-") or not name.endswith(".jsonl"):
            continue
        try:
            with open(LOGS / name, "w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            continue
    RT.cool_cache.update(t=0, data=None)
    await broadcast({"type": "settings", "payload": {"config": config, "ui": ui_prefs}})
    await broadcast({"type": "presets", "payload": presets})
    await broadcast({"type": "automations", "payload": automations["automations"]})
    await broadcast({"type": "restore", "payload": {"ok": True}})
    await log_activity("Configuration restored from backup", "System")
    return {"ok": True}


def _pdf_escape(s: str) -> str:
    return s.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def build_pdf(title: str, sections: List[tuple]) -> bytes:
    """Tiny dependency-free PDF writer: Helvetica text, auto-paginated.
    sections: list of (heading, [lines])."""
    pages: List[List[str]] = []
    cur: List[str] = []
    y = 742

    def new_page():
        nonlocal cur, y
        if cur:
            pages.append(cur)
        cur = []
        y = 742

    def emit(text: str, size: int = 10, bold: bool = False, gap: int = 14):
        nonlocal y
        if y < 60:
            new_page()
        font = "/F2" if bold else "/F1"
        cur.append(f"BT {font} {size} Tf 50 {y} Td ({_pdf_escape(text)}) Tj ET")
        y -= gap

    emit(title, 20, True, 28)
    emit(f"Generated {datetime.now().strftime('%d %b %Y %H:%M')} · BetterAir backup report", 9, False, 22)
    for heading, lines in sections:
        if y < 110:
            new_page()
        emit(heading, 13, True, 18)
        for ln in lines:
            # crude wrap at ~95 chars
            while len(ln) > 95:
                emit(ln[:95], 10, False, 13)
                ln = ln[95:]
            emit(ln, 10, False, 13)
        emit("", 10, False, 8)
    new_page()
    objs: List[bytes] = []
    n_pages = len(pages)
    # 1 catalog, 2 pages tree, 3 F1, 4 F2, then per page: page obj + content obj
    kids = " ".join(f"{5 + i * 2} 0 R" for i in range(n_pages))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>".encode())
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    for i, content in enumerate(pages):
        stream = "\n".join(content).encode("latin-1", "replace")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {6 + i * 2} 0 R >>".encode())
        objs.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = [0]
    for i, o in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + o + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return out.getvalue()


@app.get("/api/backup.pdf")
async def api_backup_pdf():
    cfg = config
    sections: List[tuple] = []
    sections.append(("Home & system", [
        f"Home name: {cfg.get('homeName', 'MyHome')}",
        f"Model: {cfg.get('model')}   Rate: ${cfg.get('rate', 0.30):.2f}/kWh   Tariff: {cfg.get('tariffMode', 'flat')}",
        f"Location: {cfg.get('lat')}, {cfg.get('lon')}",
        f"Daily budget: ${cfg.get('budgetDaily', 0):.2f} ({cfg.get('budgetAction', 'escalate')})",
    ]))
    if cfg.get("tariffMode") == "tou":
        tou = cfg.get("tou") or {}
        lines = [f"Peak ${tou.get('peak', 0):.2f} · Shoulder ${tou.get('shoulder', 0):.2f} · Off-peak ${tou.get('offpeak', 0):.2f} per kWh",
                 f"Daily supply charge: ${tou.get('supply', 0):.2f}"]
        for w in tou.get("windows") or []:
            days = ",".join(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][d] for d in w.get("days", []))
            lines.append(f"{w.get('period')}: {w.get('from')}–{w.get('to')} ({days})")
        sections.append(("Time-of-use tariff", lines))
    solar = cfg.get("solar") or {}
    if solar.get("enabled"):
        sections.append(("Solar", [f"Brand: {solar.get('brand')}   Inverter: {solar.get('ip')}"]))
    rb = cfg.get("roomBudgets") or {}
    if rb:
        sections.append(("Room budgets", [f"{zone_display(z)}: ${v.get('daily', 0):.2f}/day, warn at {v.get('warn', 70)}%"
                                          for z, v in rb.items()]))
    scene_lines = []
    for pid, p in (presets.get("presets") or {}).items():
        flags = ", ".join(f for f, on in (("pinned", p.get("pinHome")), ("tablet", p.get("pinTablet")),
                                          ("local", p.get("local"))) if on)
        scene_lines.append(f"{p.get('name', pid)} — {p.get('action', 'settings')}"
                           + (f" · {p.get('duration')} min" if p.get("duration") else "")
                           + (f" [{flags}]" if flags else ""))
    sections.append((f"Scenes ({len(scene_lines)})", scene_lines or ["None"]))
    auto_lines = []
    for aid, a in (automations.get("automations") or {}).items():
        conds = a.get("when", {}).get("conditions") or []
        auto_lines.append(f"{a.get('name', aid)} — {'enabled' if a.get('enabled', True) else 'disabled'}"
                          + (" · runs once" if a.get("once") else "")
                          + f" · {len(conds)} condition(s), {len(a.get('actions') or [])} action(s)")
    sections.append((f"Automations ({len(auto_lines)})", auto_lines or ["None"]))
    rep = report_available()
    if rep:
        sections.append((f"Monthly report — {rep['label']}", [
            f"Total ${rep['cost']:.2f} · {rep['kwh']} kWh · avg ${rep['avgDaily']:.2f}/day",
            f"Busiest room: {rep['busiest']['name']} ({rep['busiest']['share']}%)" if rep.get("busiest") else "",
            f"Solar coverage: {rep['solar']['coverage']}%",
        ]))
    pdf = build_pdf("BetterAir — Configuration Report", sections)
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename=betterair-report-{date.today().isoformat()}.pdf"})


# ---------------------------------------------------------------------------
# Tariff / solar API endpoints
# ---------------------------------------------------------------------------

@app.get("/api/tariff/retailers")
async def api_tariff_retailers():
    return {"retailers": AER_RETAILERS,
            "note": "QLD, NSW, VIC, SA, TAS and ACT only. WA and NT are not covered."}


@app.get("/api/tariff/plans")
async def api_tariff_plans(retailer: str, postcode: str):
    if retailer not in [r["id"] for r in AER_RETAILERS]:
        return JSONResponse({"ok": False, "error": "unknown retailer"}, status_code=400)
    if not (postcode.isdigit() and len(postcode) == 4):
        return JSONResponse({"ok": False, "error": "enter a 4-digit postcode"}, status_code=400)
    try:
        return await aer_fetch_plans(retailer, postcode)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Couldn't reach Energy Made Easy ({str(e)[:80]})"}, status_code=502)


@app.get("/api/solar/status")
async def api_solar_status():
    return {"config": config.get("solar") or {}, "live": RT.solar,
            "brands": SOLAR_BRANDS}


@app.post("/api/solar/test")
async def api_solar_test(request: Request):
    body = await request.json()
    cfg = dict(config.get("solar") or {}, **(body or {}))
    try:
        w = await solar_read_http(cfg)
        if w is None:
            w = await solar_read_modbus(cfg)
        if w is None:
            return {"ok": False, "error": "No response — check the IP, brand and that local API access is enabled"}
        return {"ok": True, "w": round(w)}
    except Exception as e:
        return {"ok": False, "error": str(e)[:140]}


@app.post("/api/solar/scan")
async def api_solar_scan(request: Request):
    script = BASE / "scan-inverters.py"
    if not script.exists():
        return JSONResponse({"ok": False, "error": "scan-inverters.py missing"}, status_code=500)
    # The host the user browses to IS the LAN address (e.g. 192.168.0.161:8080)
    # — far more reliable than the scanner's own subnet guess on Android/Termux.
    args = [sys.executable, str(script), "--json"]
    host = (request.url.hostname or "").split("%")[0]
    parts = host.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts) and parts[0] in ("10", "192", "172"):
        args += ["--subnet", ".".join(parts[:3])]

    def run():
        p = subprocess.run(args, capture_output=True, text=True, timeout=90)
        try:
            return json.loads(p.stdout)
        except Exception:
            return {"ok": False, "error": (p.stderr or "scan failed")[:200]}
    try:
        return await asyncio.to_thread(run)
    except Exception as e:
        return {"ok": False, "error": str(e)[:140]}


# ---------------------------------------------------------------------------
# Auto-update via git (only active when running from a git clone)
# ---------------------------------------------------------------------------
# Once a day at local midnight: git fetch, and if GitHub is ahead, fast-forward
# merge + restart. Any failure (offline, diverged history, dirty tree) is a
# silent skip — the running install is never broken. data/ is gitignored, so
# scenes/automations/history are never touched. Toggle: Settings → Auto-update.

UPDATE: Dict[str, Any] = {
    "git": False, "branch": "", "commit": "", "commitDate": "",
    "checking": False, "lastCheck": 0.0, "lastResult": "", "behind": False,
}


def _git(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(BASE), *args],
                          capture_output=True, text=True, timeout=timeout)


def _git_version() -> None:
    """Fill local version info (no network)."""
    try:
        r = _git("rev-parse", "--is-inside-work-tree", timeout=10)
        UPDATE["git"] = r.returncode == 0 and r.stdout.strip() == "true"
        if UPDATE["git"]:
            UPDATE["branch"] = _git("rev-parse", "--abbrev-ref", "HEAD", timeout=10).stdout.strip()
            UPDATE["commit"] = _git("rev-parse", "--short", "HEAD", timeout=10).stdout.strip()
            UPDATE["commitDate"] = _git("log", "-1", "--format=%cd", "--date=format:%d %b %Y", timeout=10).stdout.strip()
    except Exception:
        UPDATE["git"] = False


def _update_sync(apply_update: bool) -> None:
    """Blocking git check/apply (runs in a worker thread). Never raises."""
    try:
        _git_version()
        if not UPDATE["git"]:
            UPDATE["lastResult"] = "Not a git install"
            return
        f = _git("fetch", "origin", timeout=90)
        if f.returncode != 0:
            UPDATE["lastResult"] = "Couldn't reach GitHub — skipped"
            return
        if _git("rev-parse", "--abbrev-ref", "@{u}", timeout=10).returncode != 0:
            UPDATE["lastResult"] = "No upstream branch — skipped"
            return
        local = _git("rev-parse", "HEAD", timeout=10).stdout.strip()
        remote = _git("rev-parse", "@{u}", timeout=10).stdout.strip()
        UPDATE["behind"] = local != remote
        if local == remote:
            UPDATE["lastResult"] = "Up to date"
            return
        if not apply_update:
            UPDATE["lastResult"] = "Update available"
            return
        # Safety gates: fast-forward only, clean tracked tree — otherwise skip.
        if _git("merge-base", "--is-ancestor", "HEAD", "@{u}", timeout=10).returncode != 0:
            UPDATE["lastResult"] = "Local commits diverge — skipped"
            return
        # Only tracked modifications block an update — untracked runtime files
        # (data/, logs) can never conflict with a fast-forward.
        if _git("status", "--porcelain", "--untracked-files=no", timeout=15).stdout.strip():
            UPDATE["lastResult"] = "Local file changes — skipped"
            return
        changed = _git("diff", "--name-only", "HEAD", "@{u}", timeout=15).stdout
        if _git("merge", "--ff-only", "@{u}", timeout=60).returncode != 0:
            UPDATE["lastResult"] = "Update failed — kept current version"
            return
        if "requirements" in changed:
            req = "requirements-ish.txt" if "com.termux" in sys.prefix else "requirements.txt"
            p = subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(BASE / req)],
                               capture_output=True, text=True, timeout=900)
            if p.returncode != 0:
                # New deps didn't install — roll the code back so the next
                # restart still runs a working combination. Tree was verified
                # clean above; data/ is untracked and unaffected.
                _git("reset", "--hard", local, timeout=30)
                UPDATE["lastResult"] = "Dependency install failed — rolled back"
                return
        _git_version()
        UPDATE["behind"] = False
        UPDATE["lastResult"] = "Updated to " + UPDATE["commit"]
    except Exception as e:
        UPDATE["lastResult"] = f"Check failed ({e}) — skipped"


def update_status() -> Dict[str, Any]:
    return dict(UPDATE, enabled=bool(config.get("autoUpdate", True)))


async def run_update_check(apply_update: bool) -> None:
    if UPDATE["checking"]:
        return
    UPDATE["checking"] = True
    UPDATE["lastCheck"] = now()
    try:
        await asyncio.to_thread(_update_sync, apply_update)
    finally:
        UPDATE["checking"] = False
    await broadcast({"type": "update", "payload": update_status()})
    if apply_update and UPDATE["lastResult"].startswith("Updated to"):
        await broadcast({"type": "update", "payload": dict(update_status(), restarting=True)})
        await asyncio.sleep(0.5)   # let the message reach clients
        # Replace this process with the new code; clients auto-reload via the
        # build stamp and reconnect their WebSockets on their own.
        os.execv(sys.executable, [sys.executable, str(BASE / "server.py"), *sys.argv[1:]])


async def update_loop() -> None:
    def next_midnight() -> float:
        t = datetime.now()
        return (datetime.combine(t.date(), datetime.min.time()) + timedelta(days=1)).timestamp()
    target = next_midnight()
    while True:
        await asyncio.sleep(30)
        if now() < target:
            continue
        target = next_midnight()
        if RT.demo or not config.get("autoUpdate", True):
            continue
        await run_update_check(True)


@app.get("/api/update/status")
async def api_update_status():
    return update_status()


@app.post("/api/update/check")
async def api_update_check():
    """Manual 'Check now' — applies any update regardless of the auto toggle."""
    if not UPDATE["checking"]:
        asyncio.create_task(run_update_check(True))
    return {"ok": True, "checking": True}


# ---------------------------------------------------------------------------
# WebSocket live feed
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    RT.clients.append(ws)
    RT.had_clients = True
    try:
        await ws.send_text(json.dumps({"type": "state", "payload": public_state()}, ensure_ascii=False))
        await ws.send_text(json.dumps({"type": "presets", "payload": presets}, ensure_ascii=False))
        await ws.send_text(json.dumps({"type": "automations", "payload": automations["automations"]}, ensure_ascii=False))
        await ws.send_text(json.dumps({"type": "settings", "payload": {"config": config, "ui": ui_prefs}}, ensure_ascii=False))
        while True:
            raw = await ws.receive_text()
            try:
                m = json.loads(raw)
                if m.get("type") == "hello":
                    RT.ws_names[id(ws)] = str(m.get("name") or "")[:60]
            except Exception:
                pass  # plain "ping" keepalives
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if ws in RT.clients:
            RT.clients.remove(ws)
        RT.ws_names.pop(id(ws), None)

# ---------------------------------------------------------------------------
# Static frontend + startup
# ---------------------------------------------------------------------------

@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/sw.js")
async def service_worker():
    return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-store, max-age=0"})


@app.get("/static/manifest.json")
async def pwa_manifest(request: Request):
    # Orientation per device class: Android phone Chrome UAs contain "Mobile",
    # Android tablets don't. Tablets get landscape, phones stay portrait.
    ua = request.headers.get("user-agent", "")
    tablet = ("Android" in ua and "Mobile" not in ua) or "iPad" in ua or "Tablet" in ua
    data = json.loads((STATIC / "manifest.json").read_text())
    data["orientation"] = "landscape" if tablet else "portrait"
    return JSONResponse(data, headers={"Cache-Control": "no-store, max-age=0"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.on_event("startup")
async def startup():
    rotate_logs()
    purge_trash()
    # prebuilt Vacation Mode: installed once, off by default; stays deleted if the
    # user removed it (reinstall any time from Settings)
    if "vacation" not in automations["automations"] and not config.get("vacationRemoved") \
            and "vacation" not in trash.get("automations", {}):
        automations["automations"]["vacation"] = vacation_rule()
        save_json(AUTOMATIONS_F, automations)
    if RT.demo:
        RT.state = DEMO.tick()
        RT.connected = True
        RT.last_poll = now()
        seed_demo_history()
    LOOP_FACTORIES.update({
        "poll": poll_loop, "automations": automation_loop, "budget": budget_loop,
        "solar": solar_loop, "precool": precool_loop, "reports": report_loop,
        "watchdog": watchdog_loop, "update": update_loop,
    })
    for name, factory in LOOP_FACTORIES.items():
        RT.tasks[name] = asyncio.create_task(factory())
    await asyncio.to_thread(_git_version)


def main():
    global DEMO
    parser = argparse.ArgumentParser(description="BetterAir server")
    parser.add_argument("--demo", action="store_true", help="simulate a system from myplace.json")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--ssl-cert", default=None)
    parser.add_argument("--ssl-key", default=None)
    args = parser.parse_args()
    RT.demo = args.demo
    if args.demo:
        DEMO = Demo()
        RT.device_ip = "demo"
    lip = local_ip() or "localhost"
    print(f"\n  BetterAir is running{' (DEMO MODE)' if args.demo else ''}")
    print(f"  Open on this device:  http://localhost:{args.port}")
    print(f"  Open on your phone:   http://{lip}:{args.port}\n")
    kwargs = {}
    if args.ssl_cert and args.ssl_key:
        kwargs = {"ssl_certfile": args.ssl_cert, "ssl_keyfile": args.ssl_key}
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", **kwargs)


if __name__ == "__main__":
    main()