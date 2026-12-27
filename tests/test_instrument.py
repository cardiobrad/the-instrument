"""Automated tests for The Instrument CLI v0.1. Run: python3 -m unittest discover -s tests -v"""
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import bench_grimoire as bg  # noqa: E402
import meters as M  # noqa: E402
import runner as R  # noqa: E402

PY = sys.executable


def codes(receipt):
    return {w["code"] for w in receipt["warnings"]}


# ------------------------------------------------------------ mock meters

class FakePlug:
    """Power profile: idle_w normally, load_w while 'busy' is set."""
    def __init__(self, idle_w=10.0, load_w=30.0):
        self.idle_w = idle_w
        self.load_w = load_w
        self.busy = threading.Event()
        self.hits = 0

    def watts(self):
        return self.load_w if self.busy.is_set() else self.idle_w


def make_handler(plug, flavour):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            plug.hits += 1
            path = urlparse(self.path).path
            if flavour == "shelly2" and path == "/rpc/Switch.GetStatus":
                body = {"id": 0, "output": True, "apower": plug.watts(), "voltage": 241.0}
            elif flavour == "shelly1" and path == "/status":
                body = {"meters": [{"power": plug.watts(), "is_valid": True}]}
            elif flavour == "tasmota" and path == "/cm":
                body = {"StatusSNS": {"Time": "2026-12-27T12:00:00", "ENERGY": {
                    "TotalStartTime": "2026-01-01T00:00:00", "Total": 1.0, "Power": plug.watts(),
                    "Voltage": 240, "Current": 0.1}}}
            else:
                self.send_response(404)
                self.end_headers()
                return
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    return H


class MockServer:
    def __init__(self, plug, flavour):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(plug, flavour))
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return f"127.0.0.1:{self.srv.server_address[1]}"

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()


def busy_workload(plug, seconds, exit_code=0):
    def w():
        plug.busy.set()
        try:
            import time
            time.sleep(seconds)
        finally:
            plug.busy.clear()
        return {"command": "mock busy loop", "exit_code": exit_code}
    return w


PASS = lambda result: {"provided": True, "passed": True, "method": "test"}  # noqa: E731
FAIL = lambda result: {"provided": True, "passed": False, "method": "test"}  # noqa: E731


# ------------------------------------------------------------ tests

class TestTrapezoid(unittest.TestCase):
    def test_constant(self):
        self.assertAlmostEqual(R.trapezoid([(0, 10), (1, 10), (2, 10)]), 20.0)

    def test_ramp_triangle(self):
        # 0 -> 10 W over 2 s = 10 J; triangle 0,10,0 over 2 s = 10 J
        self.assertAlmostEqual(R.trapezoid([(0, 0), (2, 10)]), 10.0)
        self.assertAlmostEqual(R.trapezoid([(0, 0), (1, 10), (2, 0)]), 10.0)

    def test_uneven_steps(self):
        s = [(0.0, 5.0), (0.5, 15.0), (3.0, 15.0), (4.0, 1.0)]
        expect = 0.5 * (5 + 15) * 0.5 + 15 * 2.5 + 0.5 * (15 + 1) * 1.0
        self.assertAlmostEqual(R.trapezoid(s), expect)

    def test_window_interpolates_boundaries(self):
        s = [(0.0, 0.0), (1.0, 10.0), (2.0, 10.0)]
        # from 0.5 (5 W) to 1.5 (10 W): 0.5*(5+10)*0.5 + 10*0.5 = 8.75
        self.assertAlmostEqual(R.integrate_window(s, 0.5, 1.5), 8.75)

    def test_sine_wave(self):
        n = 20000
        s = [(i / n, 50 + 20 * math.sin(2 * math.pi * i / n)) for i in range(n + 1)]
        self.assertAlmostEqual(R.trapezoid(s), 50.0, places=6)

    def test_energy_counter_rollover(self):
        s = [(0.0, 9.0), (1.0, 9.8), (2.0, 0.4), (3.0, 1.2)]  # wraps at 10 J
        self.assertAlmostEqual(R.energy_counter_delta(s, 0.0, 3.0, wrap_j=10.0), 2.2)


class TestMockPlugs(unittest.TestCase):
    def _run(self, flavour, meter_factory, seconds=2.0, poll_hz=10.0):
        plug = FakePlug(10.0, 30.0)
        with MockServer(plug, flavour) as host:
            meter = meter_factory(host)
            rec = R.measure(meter, busy_workload(plug, seconds), baseline_s=1.0, settle_s=0.5,
                            poll_hz=poll_hz, builtin_verifier=PASS)
        return plug, rec

    def _check(self, plug, rec, backend):
        self.assertGreater(plug.hits, 10, "meter was not really polled over HTTP")
        self.assertEqual(rec["meter"]["backend"], backend)
        self.assertEqual(rec["meter"]["tier"], 1)
        self.assertEqual(rec["meter"]["tier_label"], "WALL_METER")
        res = rec["results"]
        self.assertAlmostEqual(res["baseline_power_w"], 10.0, delta=0.01)
        d = res["duration_s"]
        self.assertAlmostEqual(res["gross_joules"], 30.0 * d, delta=1.5)
        self.assertAlmostEqual(res["net_joules"], 20.0 * d, delta=1.5)
        self.assertGreater(res["gross_joules"], res["net_joules"])
        self.assertEqual(res["verified_tasks"], 1)
        phases = {s["phase"] for s in rec["samples"]}
        self.assertEqual(phases, {"baseline", "active", "settle"})

    def test_shelly_gen2(self):
        plug, rec = self._run("shelly2", lambda h: M.ShellyMeter(h))
        self._check(plug, rec, "shelly")
        self.assertEqual(rec["meter"]["detected_generation"], "gen2+")

    def test_shelly_gen1(self):
        plug, rec = self._run("shelly1", lambda h: M.ShellyMeter(h))
        self._check(plug, rec, "shelly")
        self.assertEqual(rec["meter"]["detected_generation"], "gen1")

    def test_tasmota(self):
        plug, rec = self._run("tasmota", lambda h: M.TasmotaMeter(h))
        self._check(plug, rec, "tasmota")

    def test_short_wall_run_warns_aliasing(self):
        plug, rec = self._run("shelly2", lambda h: M.ShellyMeter(h), seconds=1.0, poll_hz=2.0)
        self.assertIn("DURATION_TOO_SHORT_FOR_POLL_RATE", codes(rec))

    def test_long_enough_or_fast_poll_no_alias_warning(self):
        plug, rec = self._run("shelly2", lambda h: M.ShellyMeter(h), seconds=1.0, poll_hz=10.0)
        self.assertNotIn("DURATION_TOO_SHORT_FOR_POLL_RATE", codes(rec))

    def test_unreachable_meter_raises_not_fabricates(self):
        with self.assertRaises(M.MeterError):
            R.measure(M.ShellyMeter("127.0.0.1:9"), lambda: {"exit_code": 0}, baseline_s=0, settle_s=0)


class TestHonestyTiers(unittest.TestCase):
    def test_none_meter_null_joules(self):
        rec = R.measure(M.NoMeter(), lambda: {"exit_code": 0}, builtin_verifier=PASS)
        res = rec["results"]
        self.assertIsNone(res["gross_joules"])
        self.assertIsNone(res["net_joules"])
        self.assertIsNone(res["joules_per_verified_task"])
        self.assertEqual(res["verified_tasks"], 1)
        self.assertIn("NO_METER_ATTACHED", codes(rec))
        self.assertEqual(rec["meter"]["tier"], 0)

    def test_manual_wh_and_mwh(self):
        m = M.ManualMeter(1.000, 1.010, unit="Wh")
        self.assertAlmostEqual(m.gross_joules(), 36.0)
        m2 = M.ManualMeter(100.0, 350.0, unit="mWh", manual_scope="dc")
        self.assertAlmostEqual(m2.gross_joules(), 900.0)
        rec = R.measure(m2, lambda: {"exit_code": 0}, baseline_s=0, settle_s=0, builtin_verifier=PASS, idle_w=1.0)
        self.assertAlmostEqual(rec["results"]["gross_joules"], 900.0)
        self.assertIn("DC_INPUT_NOT_AC_WALL", codes(rec))
        self.assertEqual(rec["meter"]["tier_label"], "MANUAL_METER")

    def test_manual_backwards_reading_rejected(self):
        with self.assertRaises(M.MeterError):
            M.ManualMeter(5.0, 4.0)

    def test_subsystem_scopes(self):
        self.assertIn("NOT_WALL_POWER", M.RaplMeter.scope)
        self.assertIn("CPU PACKAGE ONLY", M.RaplMeter.scope)
        self.assertIn("NOT_WALL_POWER", M.NvidiaSmiMeter.scope)
        self.assertIn("GPU BOARD ONLY", M.NvidiaSmiMeter.scope)


class TestVerifierEnforcement(unittest.TestCase):
    def test_failed_verifier_zeroes_score(self):
        plug = FakePlug()
        with MockServer(plug, "shelly2") as host:
            rec = R.measure(M.ShellyMeter(host), busy_workload(plug, 0.5), baseline_s=0.3, settle_s=0.2,
                            poll_hz=10, builtin_verifier=FAIL, tasks_offered=5)
        res = rec["results"]
        self.assertEqual(res["verified_tasks"], 0)
        self.assertIsNone(res["joules_per_verified_task"])
        self.assertIsNone(res["net_joules_per_verified_task"])
        self.assertIsNotNone(res["gross_joules"], "energy spent is still reported honestly")
        self.assertIn("VERIFICATION_FAILED_NO_JOULE_SCORE", codes(rec))

    def test_missing_verifier_is_not_verified(self):
        rec = R.measure(M.NoMeter(), lambda: {"exit_code": 0})
        self.assertEqual(rec["results"]["verified_tasks"], 0)
        self.assertIn("NO_VERIFIER_PROVIDED", codes(rec))

    def test_crashed_workload_fails_even_if_verifier_passes(self):
        rec = R.measure(M.NoMeter(), lambda: {"exit_code": 3}, builtin_verifier=PASS)
        self.assertEqual(rec["results"]["verified_tasks"], 0)

    def test_cli_verify_cmd_exit_codes(self):
        tmp = tempfile.mkdtemp()
        try:
            ok = subprocess.run([PY, os.path.join(ROOT, "instrument.py"), "run", "--meter", "none",
                                 "--cmd", f'"{PY}" -c "print(42)"', "--verify-cmd", f'"{PY}" -c "exit(0)"',
                                 "--receipts-dir", tmp], capture_output=True, text=True)
            bad = subprocess.run([PY, os.path.join(ROOT, "instrument.py"), "run", "--meter", "none",
                                  "--cmd", f'"{PY}" -c "print(42)"', "--verify-cmd", f'"{PY}" -c "exit(1)"',
                                  "--receipts-dir", tmp], capture_output=True, text=True)
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(bad.returncode, 1, bad.stderr)
            recs = sorted(os.listdir(tmp))
            self.assertEqual(len(recs), 2)
            loaded = []
            for f in recs:
                with open(os.path.join(tmp, f)) as fh:
                    loaded.append(json.load(fh))
            self.assertEqual(sorted(r["results"]["verified_tasks"] for r in loaded), [0, 1])
        finally:
            shutil.rmtree(tmp)


class TestReceipts(unittest.TestCase):
    def test_hash_and_tamper_detection(self):
        tmp = tempfile.mkdtemp()
        try:
            rec = R.measure(M.NoMeter(), lambda: {"exit_code": 0, "command": "x"}, builtin_verifier=PASS)
            path = R.write_receipt(rec, tmp)
            self.assertTrue(os.path.basename(path).startswith("receipt_"))
            self.assertTrue(R.check_receipt(path)["ok"])
            cli = subprocess.run([PY, os.path.join(ROOT, "instrument.py"), "verify-receipt", path],
                                 capture_output=True, text=True)
            self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            # change exactly one byte: verified_tasks 1 -> 9
            tampered = text.replace('"verified_tasks": 1', '"verified_tasks": 9', 1)
            self.assertNotEqual(tampered, text)
            self.assertEqual(sum(a != b for a, b in zip(tampered, text)), 1)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(tampered)
            self.assertFalse(R.check_receipt(path)["ok"])
            cli = subprocess.run([PY, os.path.join(ROOT, "instrument.py"), "verify-receipt", path],
                                 capture_output=True, text=True)
            self.assertEqual(cli.returncode, 1)
            self.assertIn("HASH MISMATCH", cli.stdout)
        finally:
            shutil.rmtree(tmp)

    def test_receipt_contents(self):
        rec = R.measure(M.NoMeter(), lambda: {"exit_code": 0, "command": "demo"}, builtin_verifier=PASS)
        for key in ("system", "workload", "verification", "samples", "meter", "results"):
            self.assertIn(key, rec)
        for key in ("os", "cpu", "python"):
            self.assertIn(key, rec["system"])


class TestGrimoireBench(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = bg.select_cases(bg.load_cases()["cases"], 12)

    def _check(self, force_stdlib):
        fields = bg.prepare(self.cases, force_stdlib)
        full = bg.run_full(fields, force_stdlib)
        filt = bg.run_filtered(fields, force_stdlib)
        cmp = bg.compare(self.cases, full, filt)
        self.assertTrue(cmp["equivalent"], cmp)
        self.assertTrue(cmp["zero_miss"], cmp)
        self.assertTrue(cmp["matches_audit"], cmp)
        self.assertTrue(bg.verification_passed(cmp))
        return full, filt

    def test_stdlib_backend(self):
        self._check(True)

    @unittest.skipIf(bg.np is None, "numpy not installed")
    def test_numpy_backend_matches_stdlib(self):
        a, _ = self._check(False)
        b, _ = self._check(True)
        self.assertEqual(a, b)

    def test_filter_catches_a_planted_miss(self):
        fields = bg.prepare(self.cases, True)
        full = bg.run_full(fields, True)
        # an absurdly high cutoff skips everything, so every positive becomes a miss
        filt = bg.run_filtered(fields, True, cutoff=1e9)
        cmp = bg.compare(self.cases, full, filt)
        self.assertGreater(cmp["missed_positives"], 0)
        self.assertFalse(bg.verification_passed(cmp))

    def test_cli_bench_and_receipts(self):
        tmp = tempfile.mkdtemp()
        try:
            p = subprocess.run([PY, os.path.join(ROOT, "instrument.py"), "bench-grimoire", "--meter", "none",
                                "--cases", "6", "--receipts-dir", tmp], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            files = sorted(os.listdir(tmp))
            self.assertEqual(len(files), 3)
            v = subprocess.run([PY, os.path.join(ROOT, "instrument.py"), "verify-receipt"] +
                               [os.path.join(tmp, f) for f in files], capture_output=True, text=True)
            self.assertEqual(v.returncode, 0, v.stdout)
        finally:
            shutil.rmtree(tmp)


if __name__ == "__main__":
    unittest.main()
