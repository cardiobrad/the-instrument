"""Regression test for cardiobrad/the-instrument v0.1 (220867a).

Place this file in tests/ in a checkout of the project and run from its root
    python -m unittest discover -s tests -p test_meter_boundary.py -v

The synthetic plug samples at response time. No plug, credentials or network are
needed. Expected on v0.1: the last assertion fails. A fix should flag the
unreliable run and withhold its score, or otherwise recover accurate energy.
This is an engineering regression threshold for this controlled test only.
"""
import sys
from pathlib import Path
import threading
import time
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent if HERE.name == 'tests' else HERE))
import runner
import meters


class ReplyTimePlug(meters.TasmotaMeter):
    def __init__(self, slow):
        super().__init__('example.invalid')
        self.active = threading.Event()
        self.late = threading.Event()
        self.slow = slow
        self.started = 0.0

    def read_power_w(self):
        if (self.slow and self.active.is_set() and not self.late.is_set()
                and time.monotonic() - self.started > 9.0):
            self.late.set()
            time.sleep(1.55)
        return 30.0 if self.active.is_set() else 10.0

    def workload(self):
        self.started = time.monotonic()
        self.active.set()
        time.sleep(10.4)
        self.active.clear()
        return {'exit_code': 0}


class EndOfWorkload(unittest.TestCase):
    def test_late_reply_must_not_silently_undercount(self):
        for slow in (False, True):
            with self.subTest(delayed=slow):
                meter = ReplyTimePlug(slow)
                r = runner.measure(
                    meter, meter.workload, baseline_s=2.05, settle_s=1.0,
                    poll_hz=5, builtin_verifier=lambda result: {
                        'provided': True, 'passed': result['exit_code'] == 0})
                self.assertEqual(slow, meter.late.is_set())
                results = r['results']
                joules = results['gross_joules']
                expected = 30.0 * results['duration_s']
                warnings = [w['code'] for w in r['warnings']]
                print('delayed=%s nominal=%.2f J reported=%s J gap=%s s warnings=%s' %
                      (slow, expected, joules, r['protocol']['max_sample_gap_s'], warnings))
                if slow and results['gross_joules_per_verified_task'] is None:
                    self.assertTrue(warnings or r['meter_errors'])
                    continue
                self.assertIsNotNone(joules)
                self.assertAlmostEqual(
                    joules, expected, delta=0.03 * expected,
                    msg='A reply crossing workload end must not yield an unreliable score.')


if __name__ == '__main__':
    unittest.main()
