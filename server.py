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
import io
import json
import math
import os
import socket
import subprocess
import sys
import time
import uuid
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
if "lat" not in config or "lon" not in config:
    config.setdefault("lat", -27.4698)   # Brisbane default
    config.setdefault("lon", 153.0251)
    config.setdefault("locSource", "default")
    save_json(CONFIG_F, config)
presets: Dict[str, Any] = load_json(PRESETS_F, {"presets": {}})
automations: Dict[str, Any] = load_json(AUTOMATIONS_F, {"automations": {}})
ui_prefs: Dict[str, Any] = load_json(UI_F, {"zones": {}, "theme": "auto"})
automation_log: List[Dict[str, Any]] = load_json(AUTOLOG_F, [])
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
        self.last_error: str = ""
        self.fail_count: int = 0
        self.discovering: bool = False
        self.clients: List[WebSocket] = []
        self.prev_flat: Dict[str, Any] = {}      # flattened state for change triggers
        self.cond_latched: Dict[str, bool] = {}  # automation edge detection
        self.last_fired: Dict[str, float] = {}
        self.last_log: float = 0.0
        self.pending: Dict[str, float] = {}      # optimistic overrides -> expiry
        self.budget_stage: int = 0
        self.budget_day: str = ""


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
                    rate = 0.012 if open_zones else 0.004   # °C per second-ish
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
    zone_ids = list((ac.get("zones") or {}).keys())
    base = {z: float(ac["zones"][z].get("measuredTemp") or 26) or 26 for z in zone_ids}
    end = int(now())
    start = end - 24 * 3600
    # group rows by date so they land in the right daily file
    by_day: Dict[str, List[str]] = {}
    for t in range(start, end, 60):
        dt = datetime.fromtimestamp(t)
        hour = dt.hour + dt.minute / 60.0
        # daily swing: warmest ~15:00, coolest ~05:00
        daily = 2.6 * math.sin((hour - 9) / 24 * 2 * math.pi)
        # AC cycles on during the hot part of the day
        ac_on = 11 <= hour <= 23
        row_zones = {}
        for z in zone_ids:
            b = base[z]
            drift = daily + rng.uniform(-0.15, 0.15)
            cooling = -3.2 if (ac_on and ac["zones"][z].get("state") == "open") else 0.0
            m = round(b + drift + cooling + rng.uniform(-0.1, 0.1), 1)
            row_zones[z] = {"m": m, "s": ac["zones"][z].get("setTemp", 24),
                            "open": 1 if ac["zones"][z].get("state") == "open" else 0}
        snap = {"t": t, "ac": {"ac1": {
            "state": "on" if ac_on else "off", "mode": "cool", "fan": "medium",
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
    """Merge change into cached state immediately; poll reconciles with reality."""
    if RT.state:
        deep_merge(RT.state, {"aircons": payload})
    # only freeze the fields we actually changed, so sensor readings keep flowing
    for ac_id, ac in payload.items():
        if not isinstance(ac, dict):
            continue
        for k in (ac.get("info") or {}):
            RT.pending[f"{ac_id}.info.{k}"] = now() + 8.0
        for z_id, z in (ac.get("zones") or {}).items():
            for k in z:
                RT.pending[f"{ac_id}.zones.{z_id}.{k}"] = now() + 8.0


def reconcile(state: Dict[str, Any]) -> Dict[str, Any]:
    """Keep optimistic values for a few seconds so UI doesn't flicker back."""
    t = now()
    RT.pending = {p: exp for p, exp in RT.pending.items() if exp > t}
    if not RT.pending:
        return state
    for ac_id, ac in (state.get("aircons") or {}).items():
        for k in list((ac.get("info") or {}).keys()):
            path = f"{ac_id}.info.{k}"
            if path in RT.pending:
                ac["info"][k] = RT.state.get("aircons", {}).get(ac_id, {}).get("info", {}).get(k, ac["info"][k])
        for z_id, z in (ac.get("zones") or {}).items():
            for k in list(z.keys()):
                path = f"{ac_id}.zones.{z_id}.{k}"
                if path in RT.pending:
                    z[k] = RT.state.get("aircons", {}).get(ac_id, {}).get("zones", {}).get(z_id, {}).get(k, z[k])
    return state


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
                    RT.state = reconcile(data)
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
                await check_room_timers()
                await push_state()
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
# Temperature logging + analytics
# ---------------------------------------------------------------------------

async def maybe_log() -> None:
    if now() - RT.last_log < LOG_INTERVAL or not RT.state.get("aircons"):
        return
    RT.last_log = now()
    rotate_logs()
    snap: Dict[str, Any] = {"t": int(now()), "ac": {}}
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
            with open(f, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                        if cutoff <= row.get("t", 0) < end:
                            rows.append(row)
                    except Exception:
                        continue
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
        if act.get("type") == "preset":
            p = presets["presets"].get(act.get("id"))
            if p:
                await apply_change(with_scene_duration(p), source="automation-preset")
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
                save_json(AUTOMATIONS_F, automations)
                await broadcast({"type": "automation", "payload": entry})
        except Exception:
            continue


async def apply_change(payload: Dict[str, Any], source: str = "user") -> Dict[str, Any]:
    apply_optimistic(payload)
    await push_state()
    ok = await send_to_device(payload)
    if not ok and not RT.demo:
        RT.fail_count += 1
        if RT.fail_count >= 3 and RT.connected:
            RT.connected = False
            asyncio.create_task(ensure_connection())
    return {"ok": ok, "source": source}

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
    return await apply_change(payload)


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
        config.update(body["config"])
        save_json(CONFIG_F, config)
    if "ui" in body:
        deep_merge(ui_prefs, body["ui"])
        save_json(UI_F, ui_prefs)
    await broadcast({"type": "settings", "payload": {"config": config, "ui": ui_prefs}})
    return {"ok": True}


# ---- presets ----

@app.get("/api/presets")
async def api_presets():
    return presets


@app.post("/api/presets")
async def api_save_preset(request: Request):
    body = await request.json()
    pid = body.get("id") or f"p{uuid.uuid4().hex[:8]}"
    body["id"] = pid
    presets["presets"][pid] = body
    save_json(PRESETS_F, presets)
    await broadcast({"type": "presets", "payload": presets})
    return {"ok": True, "id": pid}


@app.delete("/api/presets/{pid}")
async def api_delete_preset(pid: str):
    presets["presets"].pop(pid, None)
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
async def api_apply_preset(pid: str):
    p = presets["presets"].get(pid)
    if not p:
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    return await apply_change(with_scene_duration(p), source="preset")


# ---- automations ----

@app.get("/api/automations")
async def api_automations():
    return {"automations": automations["automations"], "log": automation_log[-50:]}


@app.post("/api/automations")
async def api_save_automation(request: Request):
    body = await request.json()
    aid = body.get("id") or f"a{uuid.uuid4().hex[:8]}"
    body["id"] = aid
    automations["automations"][aid] = body
    save_json(AUTOMATIONS_F, automations)
    await broadcast({"type": "automations", "payload": automations["automations"]})
    return {"ok": True, "id": aid}


@app.delete("/api/automations/{aid}")
async def api_delete_automation(aid: str):
    automations["automations"].pop(aid, None)
    save_json(AUTOMATIONS_F, automations)
    await broadcast({"type": "automations", "payload": automations["automations"]})
    return {"ok": True}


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


# ---- history / analytics ----

@app.get("/api/history")
async def api_history(hours: float = 24, max: int = 500, date: Optional[str] = None):
    rows = read_history(hours, max, date)
    return {"rows": rows, "hours": hours, "date": date}


@app.get("/api/history.csv")
async def api_history_csv(hours: float = 24, date: Optional[str] = None):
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
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=betterair-history.csv"})


@app.get("/api/analytics")
async def api_analytics(hours: float = 24, date: Optional[str] = None):
    rows = read_history(hours, 100000, date)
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
    Returns (kwh, buckets, day_map, zone_energy). Averaging consecutive power
    estimates tracks compressor ramping far better than step-holding each sample.
    zone_energy splits each interval's energy evenly across the rooms that were
    open during it (energy with no open rooms stays unattributed system draw)."""
    kwh = 0.0
    buckets: Dict[int, Dict[str, Any]] = {}
    day_map: Dict[str, float] = {}
    zone_kwh: Dict[str, float] = {}
    zone_buckets: Dict[str, Dict[int, float]] = {}
    prev_t, prev_kw, prev_open = None, None, []
    for r in rows:
        ac = next(iter((r.get("ac") or {}).values()), None)
        if not ac:
            continue
        kw = estimate_kw(ac, spec)
        info = ac.get("info") or ac
        on = 1 if info.get("state") == "on" else 0
        open_ids = [zid for zid, z in (ac.get("zones") or {}).items()
                    if z.get("open") == 1 or z.get("state") == "open"]
        if prev_t is not None:
            dt = min(r["t"] - prev_t, 180)
            if dt > 0:
                e = (prev_kw + kw) / 2.0 * dt / 3600.0
                kwh += e
                day = datetime.fromtimestamp(r["t"]).date().isoformat()
                day_map[day] = day_map.get(day, 0.0) + e
                if hourly:
                    key = int(r["t"] // 3600 * 3600)
                    label = datetime.fromtimestamp(key).strftime("%H:%M")
                else:
                    key = int(datetime.fromtimestamp(r["t"]).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
                    label = datetime.fromtimestamp(key).strftime("%d %b")
                b = buckets.setdefault(key, {"label": label, "t": key, "kwh": 0.0, "on": 0, "n": 0})
                b["kwh"] += e
                b["on"] += on
                b["n"] += 1
                if prev_open:
                    share = e / len(prev_open)
                    for zid in prev_open:
                        zone_kwh[zid] = zone_kwh.get(zid, 0.0) + share
                        zb = zone_buckets.setdefault(zid, {})
                        zb[key] = zb.get(key, 0.0) + share
        prev_t, prev_kw, prev_open = r["t"], kw, open_ids
    return kwh, buckets, day_map, {"kwh": zone_kwh, "buckets": zone_buckets}


def day_energy_map(days: int = 15) -> Dict[str, float]:
    spec = model_spec()
    rows = read_history(24 * days, 200000)
    _, _, dm, _ = integrate(rows, spec, False)
    return dm


@app.get("/api/cost")
async def api_cost(hours: float = 24, date: Optional[str] = None):
    spec = model_spec()
    rate = float(config.get("rate", RATE) or RATE)
    rows = read_history(hours, 100000, date)
    hourly = bool(date) or hours <= 48
    kwh, buckets, by_day, zone_energy = integrate(rows, spec, hourly)
    series = [{"label": b["label"], "t": b["t"], "kwh": round(b["kwh"], 3),
               "cost": round(b["kwh"] * rate, 2),
               "onFrac": round(b["on"] / b["n"], 2) if b["n"] else 0}
              for _, b in sorted(buckets.items())]
    bucket_keys = sorted(buckets.keys())
    rooms = {
        zid: {
            "kwh": round(zk, 3), "cost": round(zk * rate, 2),
            "series": [{"t": k, "cost": round(zone_energy["buckets"].get(zid, {}).get(k, 0.0) * rate, 3)}
                       for k in bucket_keys],
        }
        for zid, zk in zone_energy["kwh"].items()
    }
    # historical comparison (independent of selected range)
    dm = day_energy_map(15)
    today = date_today = datetime.now().date()
    yest = today - timedelta(days=1)
    t_kwh = dm.get(today.isoformat(), 0.0)
    y_kwh = dm.get(yest.isoformat(), 0.0)
    week = sum(v for d, v in dm.items() if (today - datetime.fromisoformat(d).date()).days < 7)
    lastweek = sum(v for d, v in dm.items() if 7 <= (today - datetime.fromisoformat(d).date()).days < 14)
    earliest = min((datetime.fromisoformat(d).date() for d in dm), default=today)
    week_available = (today - earliest).days >= 7
    def pct(cur, prev):
        return round((cur - prev) / prev * 100, 1) if prev > 0.01 else None
    live_ac = next(iter((RT.state.get("aircons") or {}).values()), None)
    current_w = round(estimate_kw(live_ac, spec) * 1000) if live_ac else 0
    return {
        "rate": rate, "kwh": round(kwh, 3), "cost": round(kwh * rate, 2),
        "currentW": current_w, "model": config.get("model", "myair5_medium"),
        "customKw": config.get("customKw", 3.0),
        "models": [{"id": m["id"], "label": m["label"]} for m in MODELS],
        "days": [{"date": d, "kwh": round(v, 3), "cost": round(v * rate, 2)} for d, v in sorted(by_day.items())],
        "series": series, "hourly": hourly, "rooms": rooms,
        "hours": hours, "date": date,
        "todayCost": round(t_kwh * rate, 2), "todayKwh": round(t_kwh, 3),
        "compare": {
            "todayKwh": round(t_kwh, 2), "yesterdayKwh": round(y_kwh, 2),
            "todayVsYesterday": pct(t_kwh, y_kwh),
            "weekKwh": round(week, 2), "lastWeekKwh": round(lastweek, 2),
            "weekVsLastWeek": pct(week, lastweek) if week_available else None,
            "weekAvailable": week_available,
        },
        "budget": {"daily": float(config.get("budgetDaily", 0) or 0),
                   "action": config.get("budgetAction", "escalate"),
                   "spent": round(t_kwh * rate, 2), "stage": RT.budget_stage},
    }


async def budget_loop() -> None:
    """Daily spend guard: warn / restrict to Low / escalate warn->low->off."""
    while True:
        await asyncio.sleep(AUTOMATION_TICK)
        try:
            budget = float(config.get("budgetDaily", 0) or 0)
            action = config.get("budgetAction", "escalate")
            today = date.today().isoformat()
            if RT.budget_day != today:
                RT.budget_day = today
                RT.budget_stage = 0
            if budget <= 0 or not RT.state.get("aircons"):
                if RT.budget_stage:
                    RT.budget_stage = 0
                    await broadcast({"type": "budget", "payload": {"spent": 0, "budget": budget, "stage": 0, "action": action}})
                continue
            rate = float(config.get("rate", RATE) or RATE)
            rows = read_history(24, 100000, today)
            kwh, _, _, _ = integrate(rows, model_spec(), True)
            spent = kwh * rate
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
            await broadcast({"type": "budget", "payload": {
                "spent": round(spent, 2), "budget": budget, "stage": RT.budget_stage, "action": action}})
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
    try:
        await ws.send_text(json.dumps({"type": "state", "payload": public_state()}, ensure_ascii=False))
        await ws.send_text(json.dumps({"type": "presets", "payload": presets}, ensure_ascii=False))
        await ws.send_text(json.dumps({"type": "automations", "payload": automations["automations"]}, ensure_ascii=False))
        await ws.send_text(json.dumps({"type": "settings", "payload": {"config": config, "ui": ui_prefs}}, ensure_ascii=False))
        while True:
            await ws.receive_text()  # client pings; ignore content
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if ws in RT.clients:
            RT.clients.remove(ws)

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
    if RT.demo:
        RT.state = DEMO.tick()
        RT.connected = True
        RT.last_poll = now()
        seed_demo_history()
    asyncio.create_task(poll_loop())
    asyncio.create_task(automation_loop())
    asyncio.create_task(budget_loop())
    await asyncio.to_thread(_git_version)
    asyncio.create_task(update_loop())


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