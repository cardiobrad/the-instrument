"""Independent offline timing & verification trial. No meter access, no upload."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import runner

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="All 900 cases. Slow without NumPy.")
    args = parser.parse_args()
    dest = ROOT / "send-back.txt"
    log = ["The Instrument " + runner.VERSION + " | offline software check",
           "Python " + sys.version.split()[0], "Physical joules: null"]
    def report(line):
        log.append(line)
        dest.write_text("\n".join(log)+"\n", encoding="utf-8")
        print(line, flush=True)
    report("Running synthetic meter test (~27 seconds)...")
    proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests",
                          "-p", "test_meter_boundary.py", "-v"], cwd=ROOT,
                          stdout=subprocess.PIPE, text=True)
    lines = [s for s in proc.stdout.splitlines() if s.startswith("delayed=")]
    for line in lines:
        report("SYNTHETIC " + line)
    if (proc.returncode or len(lines)!=2 or "reported=None" in lines[0]
            or "reported=None" not in lines[1] or "UNRELIABLE_METER_TIMING" not in lines[1]):
        report("FAIL: synthetic timing check. Please share this summary.")
        return 1
    cases = 900 if args.full else 6
    report("Synthetic test passed. Running %d GRIMOIRE cases with no meter..." % cases)
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.run([sys.executable, "instrument.py", "bench-grimoire", "--cases",
                              str(cases), "--meter", "none", "--json", "--receipts-dir", tmp],
                             cwd=ROOT, stdout=subprocess.PIPE, text=True)
        if proc.returncode:
            report("FAIL: benchmark exit %d" % proc.returncode)
            return 1
        c = json.loads(proc.stdout)
        files = list(Path(tmp).glob("*.json"))
        integrity = len(files)==3 and all(runner.check_receipt(f)["ok"] for f in files)
        v = c["verification"]
        counts = [v[x] for x in ("cases","positives_full","skipped_by_filter","missed_positives")]
        report("Backend: " + c["backend"])
        report("Cases / positives / skips / misses: " + " / ".join(map(str,counts)))
        report("Compute seconds full / filtered: %s / %s" % (c["timing"]["full_compute_s"],
                                                             c["timing"]["filtered_compute_s"]))
        report("Three receipt hashes valid: " + str(integrity))
        if not (integrity and c["verification_passed"] and counts[0]==cases and
                (not args.full or counts==[900,519,164,0]) and
                all(c["energy"][name+"_gross_joules"] is None for name in ("full","filtered"))):
            report("FAIL: benchmark or receipts")
            return 1
    report("PASS: offline checks only. No wall energy measured.")
    print("Review send-back.txt before sharing it. Nothing was sent.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
