"""Regression tests for the metering protocol. All readings here are synthetic."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import instrument
import meters as M
import runner as R


class Protocol(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def cli(self, *argv):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return instrument.main([*argv, "--receipts-dir", str(self.tmp), "--json"])

    def test_manual_prompt_order_without_artificial_sleeps(self):
        calls = []
        def ask():
            calls.append("read")
            return str(len(calls))
        def task():
            calls.append("work")
            return {"exit_code": 0}
        with patch("builtins.input", ask), patch("runner.time.sleep") as sleep:
            r = R.measure(M.ManualMeter(), task)
        sleep.assert_not_called()
        self.assertEqual(calls, ["read", "work", "read"])
        self.assertEqual(r["results"]["gross_joules"], 7200)
        self.assertEqual(r["protocol"]["settle_s"], 0)

    def test_manual_benchmark_separate_registers(self):
        bg = instrument.bg
        cases = [{"ref_y": 1, "ref_am": 3.0}]
        with patch("builtins.input", side_effect=["1", "3", "4", "5"]), \
                patch.object(bg, "load_cases", return_value={"cases": cases}), \
                patch.object(bg, "prepare", return_value=[]), \
                patch.object(bg, "run_full", return_value=[True]), \
                patch.object(bg, "run_filtered", return_value=[dict(score=3.0, skipped=False, label=True)]):
            self.assertEqual(self.cli("bench-grimoire", "--meter", "manual_wh", "--manual-resolution", "0.01"), 0)
        c = json.loads(self.out.getvalue())
        self.assertEqual(c["energy"]["full_gross_joules"], 7200)
        self.assertEqual(c["energy"]["filtered_gross_joules"], 3600)
        self.assertEqual(c["energy"]["gross_joule_reduction_pct"], 50)
        self.assertTrue(all(R.check_receipt(f)["ok"] for f in self.tmp.glob("*.json")))

    def test_manual_benchmark_rejects_preset_pair(self):
        self.assertEqual(self.cli("bench-grimoire", "--meter", "manual_wh",
                                  "--manual-start", "1", "--manual-end", "2"), 3)
        self.assertFalse(list(self.tmp.iterdir()))

    def test_manual_inputs(self):
        for bad in ["nan", "inf", "-1", "bad"]:
            with patch("builtins.input", return_value=bad):
                self.assertEqual(self.cli("run", "--meter", "manual_wh", "--cmd", "unused"), 3)
        with patch("builtins.input", side_effect=["2", "1"]):
            self.assertEqual(self.cli("run", "--meter", "manual_wh", "--cmd", "exit 0"), 3)

    def test_idle_request_must_finish_before_work_starts(self):
        # Keep the first background request outstanding across the planned
        # baseline boundary. The driver returns power at reply time.
        active = threading.Event()
        request = threading.Event()
        def delayed_read():
            if threading.current_thread() is not threading.main_thread() and not request.is_set():
                request.set()
                time.sleep(.08)
            return 30 if active.is_set() else 10
        def workload():
            active.set()
            time.sleep(.15)
            active.clear()
            return {"exit_code": 0}
        m = M.TasmotaMeter("example.invalid")
        with patch.object(m, "read_power_w", delayed_read):
            receipt = R.measure(m, workload, baseline_s=.04, settle_s=.03, poll_hz=50)
        self.assertTrue(request.is_set())
        self.assertEqual(receipt["results"]["baseline_power_w"], 10)
        self.assertFalse(receipt["meter_errors"])
        self.assertTrue(all(row["value"] == 10 for row in receipt["samples"]
                            if row["phase"] == "baseline"))

    def test_midrun_outage_does_not_bridge_gap(self):
        active = threading.Event()
        dropped = threading.Event()
        meter = M.ShellyMeter("192.0.2.111")
        def read():
            if active.is_set() and not dropped.is_set():
                dropped.set()
                raise M.MeterError("private 192.0.2.111 secret")
            return 22
        def workload():
            active.set()
            dropped.wait(2)
            return {"exit_code": 0}
        with patch.object(meter, "open"), patch.object(meter, "read_power_w", read), \
                patch.object(instrument, "build_meter", return_value=meter), \
                patch.object(R, "run_command_workload", return_value=workload):
            rc = self.cli("run", "--meter", "shelly", "--cmd", "ignored", "--verify-cmd", "exit 0",
                          "--poll-hz", "100", "--baseline-s", ".04", "--settle-s", "0")
        self.assertTrue(dropped.is_set())
        self.assertEqual(rc, 3)
        receipt = json.loads(self.out.getvalue())
        self.assertEqual(receipt["results"]["verified_tasks"], 1)
        self.assertEqual(receipt["meter_errors"][0]["phase"], "active")
        self.assertNotIn("192.0.2.111", self.out.getvalue())
        self.assertNotIn("secret", self.out.getvalue())
        for key, value in receipt["results"].items():
            if "joule" in key or "power" in key:
                self.assertIsNone(value, key)
        self.assertTrue(R.check_receipt(next(self.tmp.glob("receipt*")))["ok"])

    def test_rapl_unwrap_each_package_before_adding(self):
        a, b, other = (self.tmp / n for n in ("a", "b", "psys"))
        a.write_text("950")
        b.write_text("1980")
        other.write_text("500")
        domains = [("package-0", a, 1000), ("package-1", b, 2000), ("psys", other, 5000)]
        meter = M.RaplMeter()
        with patch.object(M, "rapl_domains", return_value=domains):
            meter.open()
            a.write_text("30")
            b.write_text("10")
            other.write_text("1800")
            self.assertAlmostEqual(meter.read_energy_j(), 110e-6)
            self.assertEqual(meter.describe()["domains"], ["package-0", "package-1"])
            a.write_text("80")
            b.write_text("50")
            self.assertAlmostEqual(meter.read_energy_j(), 200e-6)

    def test_rapl_reject_ambiguous_domains_and_missing_range(self):
        path = self.tmp / "counter"
        path.write_text("500")
        for names in [["psys"], ["package-0", "package-0"]]:
            with patch.object(M, "rapl_domains", return_value=[(n, path, 1000) for n in names]):
                with self.assertRaises(M.MeterError):
                    M.RaplMeter().open()
        with patch.object(M, "rapl_domains", return_value=[("package-0", path, None)]):
            m = M.RaplMeter()
            m.open()
            path.write_text("1")
            with self.assertRaises(M.MeterError):
                m.read_energy_j()

    def test_bad_meter_data_returns_3(self):
        for gen, obj in [("1", {"meters": [{}]}), ("1", {"meters": [None]}),
                         ("1", {"meters": [dict(power=5, is_valid=False)]}),
                         ("2", []), ("2", {"apower": None}), ("2", {"apower": True}),
                         ("2", {"apower": "nan"}), ("2", {"apower": float("inf")})]:
            with patch.object(M, "_get_json", return_value=obj):
                self.assertEqual(self.cli("run", "--cmd", "unused", "--meter", "shelly",
                                          "--meter-host", "example.invalid", "--shelly-gen", gen), 3)
        with patch.object(M, "_get_json", return_value={"StatusSNS": {"ENERGY": {"Power": "nan"}}}):
            self.assertRaises(M.MeterError, M.TasmotaMeter("example.invalid").open)

    def test_gpu_limit(self):
        cp = subprocess.CompletedProcess([], 0, stdout="12.0\n")
        with patch.object(M.shutil, "which", return_value="nvidia-smi"), \
                patch.object(M.subprocess, "run", return_value=cp):
            for index in ("-1", "1"):
                self.assertEqual(self.cli("run", "--cmd", "unused", "--meter", "nvidia_smi",
                                          "--gpu-index", index), 3)
            self.assertEqual(M.NvidiaSmiMeter(0).read_power_w(), 12)

    def test_redaction(self):
        secret = "private-argument"
        cmd = "echo " + secret
        r = R.measure(M.NoMeter(), lambda: {"exit_code": 0, "command": cmd}, verify_cmd=cmd)
        self.assertNotIn(secret, json.dumps(r))
        for meter in (M.ShellyMeter("192.0.2.111"), M.TasmotaMeter("192.0.2.111")):
            self.assertNotIn("192.0.2.111", json.dumps(meter.describe()))

    def test_invalid_poll_or_window(self):
        for kwargs in (dict(poll_hz=0), dict(poll_hz=float("nan")), dict(baseline_s=-1),
                       dict(settle_s=float("inf"))):
            self.assertRaises(M.MeterError, R.measure, M.NoMeter(), lambda: {}, **kwargs)

    def test_no_active_power_sample(self):
        m = M.TasmotaMeter("example.invalid")
        with patch.object(m, "read_power_w", return_value=10):
            rec = R.measure(m, lambda: {"exit_code": 0}, baseline_s=.01, settle_s=0, poll_hz=.1)
        self.assertTrue(rec["meter_errors"])
        self.assertIsNone(rec["results"]["gross_joules"])
