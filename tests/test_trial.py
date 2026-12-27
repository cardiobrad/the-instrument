"""Timing guard and CLI integration tests. Data are synthetic."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import instrument
import meters
import runner


class Trial(unittest.TestCase):
    def codes(self, windows):
        return {x["error"] for x in runner.timing_faults(windows, 1.0, 1.5, .25)}

    def test_crossing_even_without_large_gap(self):
        self.assertEqual(self.codes([(.9,.91),(1.1,1.12),(1.35,1.36),(1.49,1.51),(1.6,1.61)]),
                         {"READ_CROSSED_END"})

    def test_beginning(self):
        self.assertEqual(self.codes([(.9,1.01),(1.2,1.21),(1.4,1.41),(1.6,1.61)]),
                         {"READ_CROSSED_START"})

    def test_lost_interval(self):
        self.assertEqual(self.codes([(.99,.995),(1.51,1.52)]), {"ACTIVE_SAMPLE_GAP"})

    def test_delayed_internal_read(self):
        self.assertEqual(self.codes([(.9,.91),(1.01,1.4),(1.42,1.43),(1.6,1.61)]),
                         {"ACTIVE_READ_TOO_SLOW"})

    def test_healthy(self):
        self.assertFalse(self.codes([(.9,.91),(1.1,1.12),(1.35,1.36),(1.6,1.61)]))

    def test_missing_endpoint(self):
        self.assertEqual(self.codes([(.9,.91),(1.1,1.11),(1.3,1.31)]), {"UNBRACKETED_WORKLOAD"})

    def test_exit3_on_late_valid_response(self):
        # Force the workload to finish while a successful read is pending.
        from threading import Event
        started, pending, done = Event(), Event(), Event()
        meter = meters.TasmotaMeter('example.invalid')
        def command():
            started.set()
            ok = pending.wait(2)
            done.set()
            return {"exit_code": 0 if ok else 1}
        def read():
            if started.is_set() and not done.is_set():
                pending.set()
                done.wait(2)
                time.sleep(.1)
            return 10
        with tempfile.TemporaryDirectory() as tmp, patch.object(meter, 'read_power_w', read), \
                patch.object(instrument,'build_meter',return_value=meter), \
                patch.object(runner,'run_command_workload',return_value=command), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = instrument.main(['run','--meter','tasmota','--cmd','dummy','--verify-cmd','exit 0',
                                  '--receipts-dir',tmp,'--json','--baseline-s','0',
                                  '--settle-s','0','--poll-hz','20'])
            self.assertEqual(rc,3)
            r = json.loads(out.getvalue())
            self.assertTrue(runner.check_receipt(next(Path(tmp).glob("receipt*")))["ok"])
            self.assertIn('READ_CROSSED_END', [e['error'] for e in r['meter_errors']])
            self.assertEqual(r['results']['verified_tasks'],1)
            for k, v in r['results'].items():
                if 'joule' in k or 'power' in k:
                    self.assertIsNone(v)
            self.assertTrue(all(s['reply_s'] >= s['t_s'] for s in r['samples']))
