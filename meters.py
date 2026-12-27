"""Power meter backends for The Instrument CLI v0.1.

Every backend carries a mandatory honesty tier. The tier says what the number
physically is. Wall power, a hand-read meter and an on-chip sensor are never
blurred together, and when no meter exists no joules are invented.

  Tier 1  WALL_METER         shelly, tasmota      whole-system AC wall power
  Tier 2  MANUAL_METER       manual_wh            hand-read meter (USB-C inline, Kill-A-Watt)
  Tier 3  SUBSYSTEM_SENSOR   rapl, nvidia_smi     one component only, NOT wall power
  Tier 0  NO_METER           none                 timing and verified work only

Stdlib only.
"""
from __future__ import annotations

import glob
import math
import re
import sys
import http.client
import json
import os
import platform
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from base64 import b64encode

TIER_WALL = (1, "WALL_METER")
TIER_MANUAL = (2, "MANUAL_METER")
TIER_SUBSYSTEM = (3, "SUBSYSTEM_SENSOR")
TIER_NONE = (0, "NO_METER")

J_PER_WH = 3600.0
J_PER_MWH = 3.6


class MeterError(Exception):
    """The meter could not be read. The run must not invent a value instead."""


class Meter:
    name = "base"
    tier = TIER_NONE
    scope = "undefined"
    kind = "none"            # "power" (instantaneous W), "energy" (cumulative J), "manual", "none"
    is_wall_plug = False
    default_poll_hz = 2.0

    def describe(self):
        return {
            "backend": self.name,
            "tier": self.tier[0],
            "tier_label": self.tier[1],
            "scope": self.scope,
            "is_wall_power": self.tier[1] == "WALL_METER" or (
                self.tier[1] == "MANUAL_METER" and getattr(self, "manual_scope", "") == "wall"),
        }

    def open(self):
        pass

    def close(self):
        pass

    def read_power_w(self):
        raise MeterError(f"{self.name} does not report instantaneous power")

    def read_energy_j(self):
        raise MeterError(f"{self.name} does not report cumulative energy")


# ---------------------------------------------------------------- HTTP helpers

def _get_json(url, timeout, user=None, password=None):
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "instrument-cli/0.1"})
    except ValueError as exc:
        raise MeterError("invalid meter address") from exc
    if user is not None:
        token = b64encode(f"{user}:{password or ''}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise MeterError("meter request failed") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise MeterError("meter returned invalid JSON") from exc


def reading(value):
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise MeterError("expected numeric meter reading") from exc
    if isinstance(value, bool) or not math.isfinite(n) or n < 0:
        raise MeterError("expected finite non-negative meter reading")
    return n


def _base_url(host):
    if not host:
        raise MeterError("this meter needs --meter-host (IP or hostname of the plug)")
    host = host.strip().rstrip("/")
    if not host.startswith(("http://", "https://")):
        host = "http://" + host
    return host


# ---------------------------------------------------------------- Tier 1

class ShellyMeter(Meter):
    """Shelly smart plug over local HTTP. Gen1 /status, Gen2/Gen3 /rpc."""
    name = "shelly"
    tier = TIER_WALL
    scope = "AC wall power of everything plugged into the Shelly (whole system)"
    kind = "power"
    is_wall_plug = True
    default_poll_hz = 2.0

    def __init__(self, host, generation="auto", channel=0, timeout=2.0, user=None, password=None):
        self.base = _base_url(host)
        self.generation = generation
        self.channel = int(channel)
        if self.channel < 0:
            raise MeterError("Shelly channel must be non-negative")
        self.timeout = timeout
        self.user = user
        self.password = password
        self.detected = None

    def _gen1(self):
        data = _get_json(f"{self.base}/status", self.timeout, self.user, self.password)
        channels = data.get("meters") if isinstance(data, dict) else None
        if not isinstance(channels, list) or self.channel >= len(channels):
            raise MeterError("Shelly Gen1 missing meter channel")
        item = channels[self.channel]
        if not isinstance(item, dict) or item.get("is_valid", True) is not True:
            raise MeterError("Shelly Gen1 invalid channel")
        return reading(item.get("power"))

    def _gen2(self):
        data = _get_json(f"{self.base}/rpc/Switch.GetStatus?id={self.channel}", self.timeout, self.user, self.password)
        if not isinstance(data, dict) or "apower" not in data or data.get("errors"):
            raise MeterError("Shelly Gen2/3 Switch.GetStatus has no 'apower'")
        return reading(data["apower"])

    def open(self):
        if self.generation in ("auto", "2", "3", "gen2", "gen3"):
            try:
                self._gen2()
                self.detected = "gen2+"
                return
            except MeterError:
                if self.generation != "auto":
                    raise
        self._gen1()
        self.detected = "gen1"

    def read_power_w(self):
        return self._gen1() if self.detected == "gen1" else self._gen2()

    def describe(self):
        d = super().describe()
        d["detected_generation"] = self.detected
        return d


class TasmotaMeter(Meter):
    """Tasmota plug over local HTTP: /cm?cmnd=Status%208 -> StatusSNS.ENERGY.Power."""
    name = "tasmota"
    tier = TIER_WALL
    scope = "AC wall power of everything plugged into the Tasmota plug (whole system)"
    kind = "power"
    is_wall_plug = True
    default_poll_hz = 1.0   # Tasmota teleperiod/energy refresh is typically ~1 s

    def __init__(self, host, timeout=2.0, user=None, password=None):
        self.base = _base_url(host)
        self.timeout = timeout
        self.user = user
        self.password = password

    def read_power_w(self):
        url = f"{self.base}/cm?cmnd=Status%208"
        if self.user is not None and self.password is not None:
            from urllib.parse import quote
            url += f"&user={quote(self.user)}&password={quote(self.password)}"
        data = _get_json(url, self.timeout)
        try:
            return reading(data["StatusSNS"]["ENERGY"]["Power"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MeterError("Tasmota reply has no StatusSNS.ENERGY.Power") from exc

    def open(self):
        self.read_power_w()


# ---------------------------------------------------------------- Tier 2

class ManualMeter(Meter):
    """Hand-read energy register: start and end readings in Wh or mWh."""
    name = "manual_wh"
    tier = TIER_MANUAL
    kind = "manual"

    def __init__(self, start=None, end=None, unit="Wh", manual_scope="wall", resolution=None):
        if unit not in ("Wh", "mWh"):
            raise MeterError("manual unit must be Wh or mWh")
        if manual_scope not in ("wall", "dc"):
            raise MeterError("manual scope must be wall or dc")
        if start is None and end is not None:
            raise MeterError("manual end requires a start reading")
        self.start = None if start is None else reading(start)
        self.end = None if end is None else reading(end)
        self.preset = end is not None
        self.resolution = None if resolution is None else reading(resolution)
        if self.resolution == 0:
            raise MeterError("display resolution must be positive")
        self.unit = unit
        self.manual_scope = manual_scope
        if manual_scope == "wall":
            self.scope = "hand-read AC wall energy meter (e.g. Kill-A-Watt)"
        else:
            self.scope = "hand-read DC energy meter (e.g. USB-C inline FNB48/FNB58) - device input, not AC wall"
        if self.preset and self.end < self.start:
            raise MeterError("manual end reading is lower than start reading (meter reset or typo)")

    def _ask(self, when, label):
        print(f"{label or 'run'} | reading {when} the workload ({self.unit}): ",
              file=sys.stderr, end="", flush=True)
        try:
            return reading(input())
        except (EOFError, OSError) as exc:
            raise MeterError("manual meter needs a register reading on stdin") from exc

    def before(self, label):
        if self.start is None:
            self.start = self._ask("BEFORE", label)

    def after(self, label):
        if self.end is None:
            self.end = self._ask("AFTER", label)
        if self.end < self.start:
            raise MeterError("manual register went backwards")

    def gross_joules(self):
        return reading((self.end - self.start) * (J_PER_WH if self.unit == "Wh" else J_PER_MWH))

    def resolution_j(self):
        if self.resolution is None:
            return None
        return reading(self.resolution * (J_PER_WH if self.unit == "Wh" else J_PER_MWH))

    def describe(self):
        d = super().describe()
        d.update({"start_reading": self.start, "end_reading": self.end, "unit": self.unit,
                  "manual_scope": self.manual_scope, "preset_pair": self.preset,
                  "display_step_j": self.resolution_j()})
        return d


# ---------------------------------------------------------------- Tier 3

def rapl_domains():
    """Top-level intel-rapl domains: [(name, energy_uj_path, max_range_uj)]."""
    out = []
    for d in sorted(glob.glob("/sys/class/powercap/intel-rapl:*")):
        base = os.path.basename(d)
        if base.count(":") != 1:
            continue  # sub-domains (core, uncore, dram) are inside the package
        try:
            with open(os.path.join(d, "name")) as fh:
                name = fh.read().strip()
        except OSError:
            name = base
        if not re.fullmatch(r"package-[0-9]+", name):
            continue
        energy = os.path.join(d, "energy_uj")
        try:
            with open(os.path.join(d, "max_energy_range_uj")) as fh:
                mx = int(fh.read().strip())
        except (OSError, ValueError):
            mx = None
        out.append((name, energy, mx))
    return out


class RaplMeter(Meter):
    name = "rapl"
    tier = TIER_SUBSYSTEM
    scope = "NOT_WALL_POWER - CPU PACKAGE ONLY (Intel/AMD RAPL energy counter)"
    kind = "energy"
    default_poll_hz = 10.0

    def __init__(self):
        self.domains = []

    def open(self):
        self.domains = [(n, p, mx) for n, p, mx in rapl_domains()
                        if re.fullmatch(r"package-[0-9]+", n)]
        if not self.domains or len({n for n, _, _ in self.domains}) != len(self.domains):
            raise MeterError("no unambiguous RAPL package counters")
        self.previous = {}
        self.raw_uj = {}
        self.total_uj = 0
        self.read_energy_j()  # require every package and prime its independent counter

    def read_energy_j(self):
        current = {}
        increase = 0
        for name, path, mx in self.domains:
            try:
                with open(path) as fh:
                    value = int(fh.read().strip())
            except (OSError, ValueError) as exc:
                raise MeterError(f"cannot read {name} energy counter") from exc
            if value < 0 or (mx is not None and (mx <= 0 or value > mx)):
                raise MeterError(f"{name} counter outside range")
            delta = value - self.previous.get(name, value)
            if delta < 0:
                if not mx:
                    raise MeterError(f"unknown rollover range for {name}")
                delta += mx
            current[name] = value
            increase += delta
        self.total_uj += increase
        self.raw_uj = self.previous = current
        return self.total_uj / 1e6

    def describe(self):
        d = super().describe()
        d["domains"] = [n for n, _, _ in self.domains]
        d["max_energy_range_uj"] = {n: mx for n, _, mx in self.domains}
        return d


class NvidiaSmiMeter(Meter):
    name = "nvidia_smi"
    tier = TIER_SUBSYSTEM
    scope = "NOT_WALL_POWER - GPU BOARD ONLY (nvidia-smi power.draw)"
    kind = "power"
    default_poll_hz = 5.0

    def __init__(self, gpu_index=None):
        if gpu_index is not None and gpu_index < 0:
            raise MeterError("GPU index must be non-negative")
        self.gpu_index = gpu_index

    def describe(self):
        return dict(super().describe(), gpu_index=self.gpu_index)

    def _query(self):
        exe = shutil.which("nvidia-smi")
        if not exe:
            raise MeterError("nvidia-smi not found")
        try:
            out = subprocess.run([exe, "--query-gpu=power.draw", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MeterError(f"nvidia-smi failed: {exc}") from exc
        if out.returncode != 0:
            raise MeterError("nvidia-smi returned an error: " + out.stderr.strip())
        lines = out.stdout.strip().splitlines()
        if not lines:
            raise MeterError("nvidia-smi reported no GPUs")
        if self.gpu_index is not None:
            if self.gpu_index >= len(lines):
                raise MeterError("GPU index out of range")
            return reading(lines[self.gpu_index])
        return reading(sum(reading(line) for line in lines))

    def open(self):
        self._query()

    def read_power_w(self):
        return self._query()


# ---------------------------------------------------------------- Tier 0

class NoMeter(Meter):
    name = "none"
    tier = TIER_NONE
    scope = "no power meter attached - timing and verified work only"
    kind = "none"


BACKENDS = ("shelly", "tasmota", "manual_wh", "rapl", "nvidia_smi", "none")


def probe():
    """Report which meters this machine can see locally. Never contacts the network."""
    report = {"platform": platform.platform(), "meters": []}
    cpu = RaplMeter()
    try:
        cpu.open()
        available, detail = True, ", ".join(cpu.describe()["domains"])
    except MeterError as exc:
        available, detail = False, str(exc)
    report["meters"].append({"backend": "rapl", "tier": "3 SUBSYSTEM_SENSOR",
                             "available": available, "detail": detail})
    exe = shutil.which("nvidia-smi")
    if not exe:
        report["meters"].append({"backend": "nvidia_smi", "tier": "3 SUBSYSTEM_SENSOR", "available": False,
                                 "detail": "nvidia-smi not found"})
    else:
        try:
            w = NvidiaSmiMeter()._query()
            report["meters"].append({"backend": "nvidia_smi", "tier": "3 SUBSYSTEM_SENSOR", "available": True,
                                     "detail": f"power.draw total {w} W"})
        except MeterError as exc:
            report["meters"].append({"backend": "nvidia_smi", "tier": "3 SUBSYSTEM_SENSOR", "available": False,
                                     "detail": str(exc)})
    report["meters"].append({"backend": "shelly", "tier": "1 WALL_METER", "available": None,
                             "detail": "network plug - pass --meter-host IP to use it (not probed automatically)"})
    report["meters"].append({"backend": "tasmota", "tier": "1 WALL_METER", "available": None,
                             "detail": "network plug - pass --meter-host IP to use it (not probed automatically)"})
    report["meters"].append({"backend": "manual_wh", "tier": "2 MANUAL_METER", "available": True,
                             "detail": "always available: type start/end readings from a USB-C inline meter or Kill-A-Watt"})
    report["meters"].append({"backend": "none", "tier": "0 NO_METER", "available": True,
                             "detail": "always available: timing + verified work, joules reported as null"})
    return report
