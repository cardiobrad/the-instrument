"""Strict metrology protocol and tamper-evident receipts for The Instrument CLI v0.1.

Protocol for sampled meters (Shelly, Tasmota, RAPL, nvidia-smi):
  1. idle baseline window (default 3 s) with nothing running
  2. active window: the workload runs while the meter is polled
  3. post-run settle window (default 2 s), recorded but NOT added to the run energy

  gross_joules = trapezoid integral of power over the active window
  net_joules   = gross_joules - baseline_power * active_duration

Manual meters give gross energy directly from the register difference.
With no meter, every joule field is null.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import platform
import subprocess
import sys
import threading
import time

from meters import MeterError, reading

VERSION = "0.1.1-trial1"
SHORT_RUN_S = 10.0



# ---------------------------------------------------------------- integration

def trapezoid(samples):
    """Integral of power over time.

    samples: list of (t_seconds, watts), sorted by t. Returns joules.
    Exact for any piecewise-linear waveform sampled at its breakpoints.
    """
    total = 0.0
    for (t0, p0), (t1, p1) in zip(samples, samples[1:]):
        if t1 < t0:
            raise ValueError("samples not sorted by time")
        total += 0.5 * (p0 + p1) * (t1 - t0)
    return total


def _interp(samples, t):
    """Linear interpolation of a value at time t (clamped to the ends)."""
    if t <= samples[0][0]:
        return samples[0][1]
    if t >= samples[-1][0]:
        return samples[-1][1]
    lo, hi = 0, len(samples) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if samples[mid][0] <= t:
            lo = mid
        else:
            hi = mid
    t0, p0 = samples[lo]
    t1, p1 = samples[hi]
    if t1 == t0:
        return p1
    return p0 + (p1 - p0) * (t - t0) / (t1 - t0)


def integrate_window(samples, t_start, t_end):
    """Trapezoid integral between t_start and t_end, interpolating the boundaries."""
    if t_end <= t_start or not samples:
        return 0.0
    pts = [(t_start, _interp(samples, t_start))]
    pts += [(t, p) for t, p in samples if t_start < t < t_end]
    pts.append((t_end, _interp(samples, t_end)))
    return trapezoid(pts)


def energy_counter_delta(samples, t_start, t_end, wrap_j=None):
    """Energy between t_start and t_end from a cumulative counter, handling rollover."""
    if not samples:
        return 0.0
    fixed = []
    offset = 0.0
    prev = samples[0][1]
    for t, e in samples:
        if e < prev - 1e-9:
            if not wrap_j or wrap_j <= 0:
                raise MeterError("counter decreased without a known rollover range")
            offset += wrap_j
        fixed.append((t, e + offset))
        prev = e
    return _interp(fixed, t_end) - _interp(fixed, t_start)


# ---------------------------------------------------------------- sampling

def timing_faults(windows, start, end, period):
    """Inspect host request/response intervals, never infer a device timestamp.

    Reject ambiguous workload boundaries and undersampled intervals.
    These are trial acceptance rules, not calibrated accuracy bounds.
    """
    faults = []
    for i, (sent, received) in enumerate(windows):
        codes = []
        if sent < start <= received:
            codes.append("READ_CROSSED_START")
        if sent < end <= received:
            codes.append("READ_CROSSED_END")
        if sent < end and received >= start and received - sent > period:
            codes.append("ACTIVE_READ_TOO_SLOW")
        if i and windows[i-1][0] < end and sent > start:
            if sent - windows[i-1][0] > 2 * period:
                codes.append("ACTIVE_SAMPLE_GAP")
        for code in codes:
            faults.append({"phase": "active", "error": code, "sample_index": i})
    if not windows or windows[0][0] > start or windows[-1][0] < end:
        faults.append({"phase": "active", "error": "UNBRACKETED_WORKLOAD"})
    return faults


class Sampler(threading.Thread):
    """Polls a meter at a fixed rate and records (monotonic t, value, phase)."""

    def __init__(self, meter, poll_hz):
        super().__init__(daemon=True)
        self.meter = meter
        self.period = 1.0 / float(poll_hz)
        self.samples = []
        self.windows = []
        self.errors = []
        self.phase = "baseline"
        self._stop_event = threading.Event()
        self.raw_counters = {}
        self._read_lock = threading.Lock()

    def begin_active(self):
        # An in-flight idle request can otherwise report workload watts as idle.
        if not self._read_lock.acquire(timeout=10):
            raise MeterError("baseline sample timed out")
        try:
            if self.errors:
                raise MeterError("baseline sampling failed")
            # A slow final idle reply can leave the preceding request stale.
            # Re-sample while still idle rather than relaxing the gap guard.
            if self.windows and time.monotonic() - self.windows[-1][0] > self.period:
                self._read()
                if self.errors:
                    raise MeterError("last idle sample failed")
            self.phase = "active"
            return time.monotonic()
        finally:
            self._read_lock.release()

    def sample(self):
        with self._read_lock:
            self._read()

    def _read(self):
        phase = self.phase
        t = time.monotonic()
        try:
            if self.meter.kind == "energy":
                v = reading(self.meter.read_energy_j())
                if hasattr(self.meter, "raw_uj"):
                    self.raw_counters[t] = dict(self.meter.raw_uj)
            else:
                v = reading(self.meter.read_power_w())
            self.windows.append((t, time.monotonic()))
            self.samples.append((t, v, phase))
        except Exception as exc:
            # A driver failure must never silently kill the sampler or expose its URL.
            self.errors.append({"phase": phase, "error": type(exc).__name__,
                                "sample_index": len(self.samples)})
            self._stop_event.set()

    def run(self):
        # One synchronous sample already exists. Offset the periodic grid
        # so integer-second windows need not coincide with a scheduled poll.
        self._stop_event.wait(self.period / 2)
        while not self._stop_event.is_set():
            t = time.monotonic()
            self.sample()
            self._stop_event.wait(max(0, self.period - (time.monotonic() - t)))

    def stop(self):
        self._stop_event.set()
        self.join(timeout=10)
        if self.is_alive():
            raise MeterError("sampler did not terminate")



# ---------------------------------------------------------------- verification

def run_verifier(verify_cmd, cwd=None, env_extra=None, timeout=None):
    """Run the deterministic verifier. Exit code 0 = pass. Anything else = fail."""
    if not verify_cmd:
        return {"provided": False, "passed": False, "exit_code": None,
                "reason": "NO_VERIFIER_PROVIDED"}
    env = dict(os.environ)
    if env_extra:
        env.update({k: str(v) for k, v in env_extra.items()})
    t0 = time.monotonic()
    try:
        proc = subprocess.run(verify_cmd, shell=True, cwd=cwd, env=env, timeout=timeout,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        code = None
    return {"provided": True, "passed": code == 0, "exit_code": code,
            "seconds": round(time.monotonic() - t0, 6)}


# ---------------------------------------------------------------- receipts

def canonical_bytes(receipt):
    body = {k: v for k, v in receipt.items() if k != "integrity"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def seal_receipt(receipt):
    digest = hashlib.sha256(canonical_bytes(receipt)).hexdigest()
    receipt["integrity"] = {
        "algorithm": "sha256",
        "sha256": digest,
        "covers": "canonical JSON (sorted keys, compact separators, UTF-8) of every field except 'integrity'",
        "note": "Tamper-evident, not tamper-proof: anyone can edit a receipt and recompute this hash. "
                "For third-party trust, publish the hash somewhere you cannot edit later.",
    }
    return receipt


def check_receipt(path):
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        return {"ok": False, "reason": f"cannot read {path}: {exc.strerror}"}
    try:
        receipt = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        return {"ok": False, "reason": f"not valid JSON: {exc}"}
    if not isinstance(receipt, dict):
        return {"ok": False, "reason": "receipt is not a JSON object"}
    integ = receipt.get("integrity")
    if not isinstance(integ, dict) or "sha256" not in integ:
        return {"ok": False, "reason": "receipt has no integrity.sha256"}
    actual = hashlib.sha256(canonical_bytes(receipt)).hexdigest()
    ok = actual == integ["sha256"]
    return {"ok": ok, "expected": integ["sha256"], "actual": actual,
            "reason": "hash matches" if ok else "HASH MISMATCH - receipt was modified after it was written"}


def write_receipt(receipt, receipts_dir):
    os.makedirs(receipts_dir, exist_ok=True)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = os.path.join(receipts_dir, f"receipt_{stamp}.json")
    n = 1
    while os.path.exists(path):
        path = os.path.join(receipts_dir, f"receipt_{stamp}_{n}.json")
        n += 1
    seal_receipt(receipt)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(receipt, fh, indent=2, ensure_ascii=False, sort_keys=True)
        fh.write("\n")
    return path


def system_metadata():
    cpu = platform.processor()
    try:
        with open("/proc/cpuinfo") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    meta = {
        "os": platform.platform(),
        "system": platform.system(),
        "machine": platform.machine(),
        "cpu": cpu,
        "cpu_count": os.cpu_count(),
        "python": sys.version.split()[0],
        "python_implementation": platform.python_implementation(),
    }
    try:
        import numpy
        meta["numpy"] = numpy.__version__
    except Exception:
        meta["numpy"] = None
    return meta


def _utc_now():
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _r(x, nd=6):
    return None if x is None else round(float(x), nd)


# ---------------------------------------------------------------- the run

def measure(meter, workload, *, baseline_s=3.0, settle_s=2.0, poll_hz=None,
            tasks_offered=1, verify_cmd=None, builtin_verifier=None,
            label=None, cwd=None, verifier_timeout=None, idle_w=None,
            extra=None):
    """Run the protocol.

    workload: zero-arg callable returning a dict with at least 'exit_code' (0 = ok).
    builtin_verifier: optional callable(result) -> dict with 'passed'.
    Returns a sealed-later receipt dict (call write_receipt to seal and save).
    """
    warnings = []
    poll_hz = reading(meter.default_poll_hz if poll_hz is None else poll_hz)
    if not 0 < poll_hz <= 10000 or 1 / poll_hz > threading.TIMEOUT_MAX:
        raise MeterError("invalid polling frequency")
    baseline_s, settle_s = reading(baseline_s), reading(settle_s)
    if max(baseline_s, settle_s) > threading.TIMEOUT_MAX:
        raise MeterError("invalid measurement window")
    if idle_w is not None:
        idle_w = reading(idle_w)
    if tasks_offered <= 0:
        raise ValueError("tasks_offered must be positive")
    active_offset = None
    started_utc = _utc_now()
    samples_record = []
    windows = []
    raw = []
    meter_errors = []
    baseline_w = None
    gross = None
    net = None
    settle_mean_w = None
    achieved_hz = None

    meter.open()
    try:
        if meter.kind in ("power", "energy"):
            sampler = Sampler(meter, poll_hz)
            tb0 = time.monotonic()
            sampler.sample()
            if sampler.errors:
                raise MeterError("initial sample failed")
            sampler.start()
            try:
                time.sleep(baseline_s)
                tb1 = ta0 = sampler.begin_active()
                active_offset = ta0 - tb0
                try:
                    result = workload()
                except Exception as exc:
                    result = {"exit_code": 1, "error_type": type(exc).__name__}
                ta1 = time.monotonic()
                sampler.phase = "settle"
                time.sleep(settle_s)
                ts1 = time.monotonic()
            finally:
                sampler.stop()
            if not sampler.errors:
                sampler.sample()  # bracket the active window even with zero settle time
            meter_errors = sampler.errors
            # Reads are serialized. Retain this order to associate each value
            # with the corresponding start and finish of the host read.
            raw = list(sampler.samples)
            windows = list(sampler.windows)
            samples_record = [{"t_s": round(t - tb0, 6), "value": v, "phase": ph,
                               "reply_s": round(reply - tb0, 6),
                               "read_duration_s": round(reply - t, 6),
                               **({"package_uj": sampler.raw_counters[t]} if t in sampler.raw_counters else {}),
                               "unit": "J_cumulative" if meter.kind == "energy" else "W"}
                              for (t, v, ph), (_, reply) in zip(raw, windows)]
            if meter_errors:
                warnings.append({"code": "METER_READ_ERRORS",
                                 "detail": f"{len(meter_errors)} meter reads failed during the run"})
            else:
                faults = timing_faults(windows, ta0, ta1, sampler.period)
                if faults:
                    meter_errors.extend(faults)
                    warnings.append({"code": "UNRELIABLE_METER_TIMING",
                                     "detail": ", ".join(sorted({f["error"] for f in faults}))})
            base_pts = [(t, v) for t, v, ph in raw if ph == "baseline"]
            settle_pts = [(t, v) for t, v, ph in raw if ph == "settle"]
            pts = [(t, v) for t, v, _ in raw]
            duration = ta1 - ta0
            if len(raw) >= 2:
                span = raw[-1][0] - raw[0][0]
                achieved_hz = (len(raw) - 1) / span if span > 0 else None
            if not meter_errors and meter.kind == "power" and not any(ta0 <= t <= ta1 for t, _ in pts):
                meter_errors.append({"phase": "active", "error": "NO_ACTIVE_POWER_SAMPLE"})
                warnings.append({"code": "TOO_FEW_SAMPLES", "detail": "No power reading during workload"})
            if meter_errors:
                warnings.append({"code": "INVALID_MEASUREMENT", "detail": "Incomplete sampling. Energy and scores withheld."})
            elif meter.kind == "power":
                if base_pts and baseline_s > 0:
                    baseline_w = (integrate_window(base_pts, tb0, tb1) / (tb1 - tb0)
                                  if len(base_pts) >= 2 else base_pts[0][1])
                if settle_s > 0 and len(settle_pts) >= 2 and ts1 > ta1:
                    settle_mean_w = integrate_window(settle_pts, ta1, ts1) / (ts1 - ta1)
                if len(pts) >= 2:
                    gross = integrate_window(pts, ta0, ta1)
            else:
                wrap = meter.wrap_j() if hasattr(meter, "wrap_j") else None
                if baseline_s > 0 and len(base_pts) >= 2 and tb1 > tb0:
                    lo, hi = base_pts[0][0], base_pts[-1][0]
                    if hi > lo:
                        baseline_w = energy_counter_delta(base_pts, lo, hi, wrap) / (hi - lo)
                if settle_s > 0 and len(settle_pts) >= 2 and ts1 > ta1:
                    settle_mean_w = energy_counter_delta(pts, ta1, ts1, wrap) / (ts1 - ta1)
                if len(pts) >= 2:
                    gross = energy_counter_delta(pts, ta0, ta1, wrap)
            if gross is None and not meter_errors:
                raise MeterError("insufficient samples")
            if gross is not None and baseline_w is not None:
                net = gross - baseline_w * duration
        elif meter.kind == "manual":
            meter.before(label)
            ta0 = time.monotonic()
            try:
                result = workload()
            except Exception as exc:
                result = {"exit_code": 1, "error_type": type(exc).__name__}
            ta1 = time.monotonic()
            meter.after(label)
            duration = ta1 - ta0
            gross = meter.gross_joules()
            if idle_w is not None:
                baseline_w = float(idle_w)
                net = gross - baseline_w * duration
            else:
                warnings.append({"code": "NO_IDLE_BASELINE_FOR_MANUAL",
                                 "detail": "net joules need an idle reading: pass --idle-w measured separately at idle"})
            step = meter.resolution_j()
            if step is None:
                warnings.append({"code": "UNKNOWN_DISPLAY_STEP", "detail": "Supply --manual-resolution in display units"})
            elif gross < step * 10:
                warnings.append({"code": "MANUAL_READING_NEAR_RESOLUTION",
                                 "detail": "Energy difference under ten display counts"})
            if meter.preset:
                warnings.append({"code": "MANUAL_PRESET_PAIR", "detail": "Supplied readings cannot be tied to this invocation."})
            warnings.append({"code": "MANUAL_WINDOW_APPROXIMATE",
                             "detail": "Human reading delay is included. Net subtracts idle for workload duration only."})
        else:
            ta0 = time.monotonic()
            try:
                result = workload()
            except Exception as exc:
                result = {"exit_code": 1, "error": f"{type(exc).__name__}: {exc}"}
            ta1 = time.monotonic()
            duration = ta1 - ta0
            warnings.append({"code": "NO_METER_ATTACHED",
                             "detail": "No power meter was attached. Joules are null on purpose; only time and verified work are reported."})
    finally:
        meter.close()

    # ---- workload status and mandatory verification
    exit_code = result.get("exit_code", 0)
    workload_ok = exit_code == 0
    if builtin_verifier is not None:
        ver = builtin_verifier(result)
        ver.setdefault("provided", True)
    else:
        ver = run_verifier(verify_cmd, cwd=cwd, timeout=verifier_timeout)
    if not ver.get("provided"):
        ver["passed"] = False
        warnings.append({"code": "NO_VERIFIER_PROVIDED",
                         "detail": "No verifier was given, so the work cannot count as verified. verified_tasks = 0."})
    if not workload_ok:
        ver = dict(ver)
        ver["passed"] = False
        ver["reason"] = f"workload exited with code {exit_code}"
    verified = int(tasks_offered) if ver.get("passed") else 0

    # ---- guardrails
    if meter.tier[1] == "SUBSYSTEM_SENSOR":
        warnings.append({"code": "SUBSYSTEM_ONLY_NOT_WALL",
                         "detail": f"{meter.name}: {meter.scope}. This excludes PSU losses, other components and the rest of the system. Do not compare it with wall-meter joules."})
    if meter.tier[1] == "MANUAL_METER" and getattr(meter, "manual_scope", "wall") == "dc":
        warnings.append({"code": "DC_INPUT_NOT_AC_WALL",
                         "detail": "Manual DC meter reads device input power after the charger/PSU losses; not AC wall power."})
    rate = achieved_hz or poll_hz
    if meter.is_wall_plug:
        warnings.append({"code": "PLUG_REFRESH_UNVERIFIED",
                         "detail": "Trial estimate only. Host timestamps cannot detect all cached or averaged values."})
    if meter.is_wall_plug and (duration < SHORT_RUN_S or duration * min(rate, poll_hz) < 10):
        warnings.append({"code": "DURATION_TOO_SHORT_FOR_POLL_RATE",
                         "detail": f"wall-plug run lasted {duration:.2f} s at ~{rate:.2f} Hz polling. Polling cannot establish plug refresh rate. Short runs risk aliasing. Aim for 60 s and at least ten samples."})
    if meter.kind in ("power", "energy") and baseline_s < 2.0:
        warnings.append({"code": "BASELINE_TOO_SHORT",
                         "detail": f"baseline window {baseline_s} s is under 2 s; idle estimate is noisy"})
    if net is not None and net < 0:
        warnings.append({"code": "NET_NEGATIVE",
                         "detail": "net joules are negative: the run drew less than the idle baseline, so the baseline was not idle or noise dominates"})
    if settle_mean_w is not None and baseline_w is not None and baseline_w > 0:
        if settle_mean_w > baseline_w * 1.10 + 0.5:
            warnings.append({"code": "SETTLE_ABOVE_BASELINE",
                             "detail": f"power after the run ({settle_mean_w:.2f} W) stayed above idle ({baseline_w:.2f} W); background work or thermal effects may contaminate the result"})

    jpvt_gross = gross / verified if (gross is not None and verified > 0) else None
    jpvt_net = net / verified if (net is not None and verified > 0) else None
    if verified == 0:
        warnings.append({"code": "VERIFICATION_FAILED_NO_JOULE_SCORE",
                         "detail": "verification did not pass, so joules per verified task is null"})

    # Keep commands, arbitrary process output, host addresses and exceptions out of receipts.
    def public_fields(fields):
        return {k: v for k, v in fields.items() if k not in ("command", "output_tail", "error", "host")}
    receipt = {
        "instrument_version": VERSION,
        "label": label,
        "started_utc": started_utc,
        "finished_utc": _utc_now(),
        "meter": public_fields(meter.describe()),
        "protocol": {
            "baseline_s": baseline_s if meter.kind in ("energy", "power") else 0.0,
            "settle_s": settle_s if meter.kind in ("energy", "power") else 0.0,
            "active_start_s": _r(active_offset),
            "active_end_s": _r(ta1 - tb0) if windows else None,
            "max_read_duration_s": _r(max((b-a for a, b in windows), default=None)),
            "timestamp_basis": "host request start, device sample time unknown" if windows else None,
            "timing_policy": "trial1: reject boundary crossings, active reads >1 period or gaps >2 periods" if windows else None,
            "power_refresh_hz": None,
            "energy_uncertainty_j": None,
            "manual_rounding_bound_j": meter.resolution_j() if meter.kind == "manual" else None,
            "max_sample_gap_s": _r(max((b[0]-a[0] for a, b in zip(raw, raw[1:])), default=None)),
            "uncertainty_status": "No calibrated error model. Polling frequency is not sensor refresh.",
            "poll_hz_requested": poll_hz if meter.kind in ("power", "energy") else None,
            "poll_hz_achieved": round(achieved_hz, 4) if achieved_hz else None,
            "integration": ("trapezoidal, boundaries linearly interpolated" if meter.kind == "power" else
                             "cumulative energy counter difference, boundaries interpolated" if meter.kind == "energy" else
                             "manual register difference" if meter.kind == "manual" else "none"),
        },
        "workload": public_fields(result),
        "verification": public_fields(ver),
        "results": {
            "duration_s": round(duration, 6),
            "baseline_power_w": _r(baseline_w),
            "settle_power_w": _r(settle_mean_w),
            "gross_joules": _r(gross),
            "net_joules": _r(net),
            "average_power_w": _r(gross / duration if meter.kind != "manual" and gross is not None and duration > 0 else None),
            "tasks_offered": int(tasks_offered),
            "verified_tasks": verified,
            "joules_per_verified_task": _r(jpvt_gross),
            "gross_joules_per_verified_task": _r(jpvt_gross),
            "net_joules_per_verified_task": _r(jpvt_net),
            "verified_tasks_per_joule_gross": _r(verified / gross if gross and verified else None, 9),
        },
        "warnings": warnings,
        "meter_errors": meter_errors,
        "samples": samples_record,
        "system": system_metadata(),
    }
    if extra:
        receipt["benchmark"] = extra
    return receipt


def run_command_workload(command, cwd=None, timeout=None, json_mode=False):
    def _w():
        t0 = time.monotonic()
        try:
            proc = subprocess.run(command, shell=True, cwd=cwd, timeout=timeout,
                                  stdout=sys.stderr if json_mode else None)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            code = -9
        return {"command": command, "exit_code": code,
                "workload_seconds": round(time.monotonic() - t0, 6)}
    return _w


# ---------------------------------------------------------------- summary

def _fmt(x, unit="", nd=3):
    if x is None:
        return "null"
    return f"{x:,.{nd}f}{unit}"


def summary_table(receipt, path=None):
    r = receipt["results"]
    m = receipt["meter"]
    v = receipt["verification"]
    rows = [
        ("Meter", f"{m['backend']}  |  Tier {m['tier']} {m['tier_label']}"),
        ("Scope", m["scope"]),
        ("Duration", _fmt(r["duration_s"], " s")),
        ("Baseline idle", _fmt(r["baseline_power_w"], " W")),
        ("Average power", _fmt(r["average_power_w"], " W")),
        ("Gross joules", _fmt(r["gross_joules"], " J")),
        ("Net joules (above idle)", _fmt(r["net_joules"], " J")),
        ("Verifier", ("PASS" if v.get("passed") else "FAIL") + ("" if v.get("provided") else " (none provided)")),
        ("Verified tasks", f"{r['verified_tasks']} of {r['tasks_offered']}"),
        ("Gross J / verified task", _fmt(r["gross_joules_per_verified_task"], " J")),
        ("Net J / verified task", _fmt(r["net_joules_per_verified_task"], " J")),
    ]
    w = max(len(k) for k, _ in rows)
    width = 76
    line = "+" + "-" * (w + 2) + "+" + "-" * (width + 2) + "+"
    title = "THE INSTRUMENT v" + VERSION + " - RUN RECEIPT"
    if receipt.get("label"):
        title += "  [" + str(receipt["label"]) + "]"
    out = [line, "| " + title[:w + width + 1].ljust(w + width + 1) + " |", line]
    for k, val in rows:
        val = str(val)
        first = True
        while True:
            chunk, val = val[:width], val[width:]
            out.append("| " + (k if first else "").ljust(w) + " | " + chunk.ljust(width) + " |")
            first = False
            if not val:
                break
    out.append(line)
    for warn in receipt["warnings"]:
        out.append(f"  ! {warn['code']}: {warn['detail']}")
    if path:
        out.append(f"  receipt: {path}")
        out.append(f"  sha256:  {receipt['integrity']['sha256']}")
    return "\n".join(out)
