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
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "instrument-cli/0.1"})
    if user is not None:
        token = b64encode(f"{user}:{password or ''}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise MeterError(f"HTTP {exc.code} from {url}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise MeterError(f"cannot reach {url}: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise MeterError(f"non-JSON reply from {url}") from exc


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
        self.timeout = timeout
        self.user = user
        self.password = password
        self.detected = None

    def _gen1(self):
        data = _get_json(f"{self.base}/status", self.timeout, self.user, self.password)
        meters = data.get("meters")
        if not isinstance(meters, list) or len(meters) <= self.channel:
            raise MeterError("Shelly Gen1 /status has no meters[%d].power" % self.channel)
        return float(meters[self.channel]["power"])

    def _gen2(self):
        data = _get_json(f"{self.base}/rpc/Switch.GetStatus?id={self.channel}", self.timeout, self.user, self.password)
        if "apower" not in data:
            raise MeterError("Shelly Gen2/3 Switch.GetStatus has no 'apower'")
        return float(data["apower"])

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
        d["host"] = self.base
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
            return float(data["StatusSNS"]["ENERGY"]["Power"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MeterError("Tasmota reply has no StatusSNS.ENERGY.Power") from exc

    def open(self):
        self.read_power_w()

    def describe(self):
        d = super().describe()
        d["host"] = self.base
        return d


# ---------------------------------------------------------------- Tier 2

class ManualMeter(Meter):
    """Hand-read energy register: start and end readings in Wh or mWh."""
    name = "manual_wh"
    tier = TIER_MANUAL
    kind = "manual"

    def __init__(self, start, end, unit="Wh", manual_scope="wall"):
        if unit not in ("Wh", "mWh"):
            raise MeterError("manual unit must be Wh or mWh")
        if manual_scope not in ("wall", "dc"):
            raise MeterError("manual scope must be wall or dc")
        self.start = float(start)
        self.end = float(end)
        self.unit = unit
        self.manual_scope = manual_scope
        if manual_scope == "wall":
            self.scope = "hand-read AC wall energy meter (e.g. Kill-A-Watt)"
        else:
            self.scope = "hand-read DC energy meter (e.g. USB-C inline FNB48/FNB58) - device input, not AC wall"
        if self.end < self.start:
            raise MeterError("manual end reading is lower than start reading (meter reset or typo)")

    def gross_joules(self):
        delta = self.end - self.start
        return delta * (J_PER_WH if self.unit == "Wh" else J_PER_MWH)

    def resolution_j(self):
        # Assume the display's last digit is the resolution: 0.001 unit.
        return 0.001 * (J_PER_WH if self.unit == "Wh" else J_PER_MWH)

    def describe(self):
        d = super().describe()
        d.update({"start_reading": self.start, "end_reading": self.end, "unit": self.unit,
                  "manual_scope": self.manual_scope})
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
        doms = rapl_domains()
        if not doms:
            raise MeterError("no /sys/class/powercap/intel-rapl:* domains on this machine")
        readable = []
        for name, path, mx in doms:
            try:
                with open(path) as fh:
                    fh.read()
                readable.append((name, path, mx))
            except OSError as exc:
                self.last_error = f"{path}: {exc.strerror}"
        if not readable:
            raise MeterError("RAPL energy counters exist but are not readable ("
                             + getattr(self, "last_error", "permission denied")
                             + "). Since 2020 they are root-only on most kernels.")
        self.domains = readable

    def read_energy_j(self):
        total = 0
        for _, path, _ in self.domains:
            with open(path) as fh:
                total += int(fh.read().strip())
        return total / 1e6

    def wrap_j(self):
        ranges = [mx for _, _, mx in self.domains if mx]
        return min(ranges) / 1e6 if ranges else None

    def describe(self):
        d = super().describe()
        d["domains"] = [n for n, _, _ in self.domains]
        return d


class NvidiaSmiMeter(Meter):
    name = "nvidia_smi"
    tier = TIER_SUBSYSTEM
    scope = "NOT_WALL_POWER - GPU BOARD ONLY (nvidia-smi power.draw)"
    kind = "power"
    default_poll_hz = 5.0

    def __init__(self, gpu_index=None):
        self.gpu_index = gpu_index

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
        vals = []
        for line in out.stdout.strip().splitlines():
            try:
                vals.append(float(line.strip()))
            except ValueError:
                raise MeterError(f"nvidia-smi power.draw not a number: {line.strip()!r} (unsupported on this GPU?)")
        if not vals:
            raise MeterError("nvidia-smi reported no GPUs")
        if self.gpu_index is not None:
            return vals[int(self.gpu_index)]
        return sum(vals)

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
    doms = rapl_domains()
    if not doms:
        report["meters"].append({"backend": "rapl", "tier": "3 SUBSYSTEM_SENSOR", "available": False,
                                 "detail": "no /sys/class/powercap/intel-rapl:* (not Linux, no RAPL, or hidden in a container/VM)"})
    else:
        ok, detail = [], []
        for name, path, _ in doms:
            try:
                with open(path) as fh:
                    val = int(fh.read().strip())
                ok.append(f"{name}={val} uJ")
            except OSError as exc:
                detail.append(f"{name}: {exc.strerror}")
        report["meters"].append({"backend": "rapl", "tier": "3 SUBSYSTEM_SENSOR", "available": bool(ok),
                                 "detail": "; ".join(ok + detail)})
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
