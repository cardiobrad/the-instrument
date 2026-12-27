#!/usr/bin/env python3
"""The Instrument CLI v0.1.1-trial1 - joule measurement and verified-work benchmark harness.

  python3 instrument.py probe-meters
  python3 instrument.py run --meter none --cmd "..." --verify-cmd "..."
  python3 instrument.py bench-grimoire --meter none
  python3 instrument.py verify-receipt receipts/receipt_<utc>.json

Python 3.8+ standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bench_grimoire as bg  # noqa: E402
import meters as M  # noqa: E402
import runner as R  # noqa: E402

DEFAULT_RECEIPTS = os.path.join(HERE, "receipts")


def build_meter(args):
    name = args.meter
    if name == "shelly":
        return M.ShellyMeter(args.meter_host, generation=args.shelly_gen, channel=args.meter_channel,
                             user=args.meter_user, password=args.meter_pass)
    if name == "tasmota":
        return M.TasmotaMeter(args.meter_host, user=args.meter_user, password=args.meter_pass)
    if name == "manual_wh":
        if args.command == "bench-grimoire" and (args.manual_start is not None or args.manual_end is not None):
            raise M.MeterError("bench-grimoire requires fresh manual readings around each path")
        return M.ManualMeter(args.manual_start, args.manual_end, unit=args.manual_unit,
                             manual_scope=args.manual_scope, resolution=args.manual_resolution)
    if name == "rapl":
        return M.RaplMeter()
    if name == "nvidia_smi":
        return M.NvidiaSmiMeter(gpu_index=args.gpu_index)
    if name == "none":
        return M.NoMeter()
    raise M.MeterError(f"unknown meter {name}")


def add_meter_args(p):
    g = p.add_argument_group("meter")
    g.add_argument("--meter", choices=M.BACKENDS, default="none")
    g.add_argument("--meter-host", help="IP/hostname of the Shelly or Tasmota plug")
    g.add_argument("--shelly-gen", default="auto", choices=["auto", "1", "2", "3", "gen2", "gen3"])
    g.add_argument("--meter-channel", type=int, default=0)
    g.add_argument("--meter-user")
    g.add_argument("--meter-pass")
    g.add_argument("--manual-resolution", type=float, help="one display step in manual units")
    g.add_argument("--manual-start", type=float, help="manual meter reading before the run")
    g.add_argument("--manual-end", type=float, help="manual meter reading after the run")
    g.add_argument("--manual-unit", choices=["Wh", "mWh"], default="Wh")
    g.add_argument("--manual-scope", choices=["wall", "dc"], default="wall",
                   help="wall = AC plug meter (Kill-A-Watt); dc = USB-C inline meter (FNB48/FNB58)")
    g.add_argument("--idle-w", type=float, help="idle watts for net joules with a manual meter")
    g.add_argument("--gpu-index", type=int, default=None, help="nvidia_smi: one GPU (default: sum of all)")
    g.add_argument("--poll-hz", type=float, default=None)
    g.add_argument("--baseline-s", type=float, default=3.0)
    g.add_argument("--settle-s", type=float, default=2.0)
    p.add_argument("--receipts-dir", default=DEFAULT_RECEIPTS)
    p.add_argument("--label")
    p.add_argument("--json", action="store_true", help="print the receipt JSON instead of the table")


def _finish(receipt, args):
    path = R.write_receipt(receipt, args.receipts_dir)
    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
        print(f"receipt: {path}", file=sys.stderr)
    else:
        print(R.summary_table(receipt, path))
    return path


def cmd_probe(args):
    rep = M.probe()
    if args.json:
        print(json.dumps(rep, indent=2))
        return 0
    print("THE INSTRUMENT v" + R.VERSION + " - meter probe")
    print("platform:", rep["platform"])
    for m in rep["meters"]:
        state = {True: "AVAILABLE", False: "not available", None: "check manually"}[m["available"]]
        print(f"  {m['backend']:<11} {m['tier']:<22} {state:<14} {m['detail']}")
    usable = [m["backend"] for m in rep["meters"] if m["available"] and m["backend"] in ("rapl", "nvidia_smi")]
    if not usable:
        print("\nNo local power sensor is readable here. Use a wall plug (shelly/tasmota), a manual meter,"
              "\nor --meter none (timing + verified work only, joules = null).")
    return 0


def cmd_run(args):
    if not args.cmd:
        print("run needs --cmd", file=sys.stderr)
        return 2
    meter = build_meter(args)
    receipt = R.measure(meter, R.run_command_workload(args.cmd, cwd=args.cwd, timeout=args.timeout, json_mode=args.json),
                        baseline_s=args.baseline_s, settle_s=args.settle_s, poll_hz=args.poll_hz,
                        tasks_offered=args.tasks, verify_cmd=args.verify_cmd, label=args.label,
                        cwd=args.cwd, idle_w=args.idle_w)
    _finish(receipt, args)
    if receipt["meter_errors"]:
        return 3
    return 0 if receipt["results"]["verified_tasks"] > 0 else 1


def cmd_verify(args):
    bad = 0
    for path in args.files:
        res = R.check_receipt(path)
        status = "OK" if res["ok"] else "FAILED"
        print(f"{status}: {path}: {res['reason']}")
        if not res["ok"]:
            bad += 1
            if "expected" in res:
                print(f"    stored:   {res['expected']}\n    computed: {res['actual']}")
    return 1 if bad else 0


def cmd_bench(args):
    blob = bg.load_cases()
    cases = bg.select_cases(blob["cases"], args.cases)
    force_stdlib = args.backend == "stdlib"
    if args.backend == "numpy" and bg.np is None:
        print("numpy requested but not installed", file=sys.stderr)
        return 2
    backend = bg.backend_name(force_stdlib)
    meter = build_meter(args)
    print(f"GRIMOIRE bench: {len(cases)} of {len(blob['cases'])} fixed width-4 cases, backend={backend}, meter={args.meter}", file=sys.stderr)
    fields = bg.prepare(cases, force_stdlib)

    state = {}

    def full_workload():
        t0 = time.perf_counter()
        state["full"] = bg.run_full(fields, force_stdlib)
        return {"command": "bench-grimoire: full reaction-diffusion batch",
                "exit_code": 0, "compute_seconds": round(time.perf_counter() - t0, 6)}

    def full_verify(result):
        labels = state.get("full")
        if labels is None or len(labels) != len(cases):
            return {"provided": True, "passed": False, "reason": "full batch did not run"}
        mism = sum(1 for l, c in zip(labels, cases) if bool(l) != bool(c["ref_y"]))
        return {"provided": True, "passed": mism == 0 and result.get("exit_code") == 0,
                "method": "every simulated label must equal Astra's recorded audit label (ref_y)",
                "label_mismatches_vs_audit": mism, "labels_sha256": bg.digest_labels(labels)}

    def filt_workload():
        t0 = time.perf_counter()
        state["filtered"] = bg.run_filtered(fields, force_stdlib)
        return {"command": "bench-grimoire: 2-input pre-filter (0.35*A + 0.20*M, cutoff %s) + retained simulations" % bg.AM_CUTOFF,
                "exit_code": 0, "compute_seconds": round(time.perf_counter() - t0, 6)}

    def filt_verify(result):
        if any(len(state.get(k, [])) != len(cases) for k in ("full", "filtered")):
            return {"provided": True, "passed": False, "reason": "a path did not run"}
        cmp = bg.compare(cases, state["full"], state["filtered"])
        state["cmp"] = cmp
        return {"provided": True, "passed": bg.verification_passed(cmp) and result.get("exit_code") == 0,
                "method": "zero missed positives, filtered labels equal full labels, both equal the audit's recorded labels and scores",
                **cmp}

    common = dict(baseline_s=args.baseline_s, settle_s=args.settle_s, poll_hz=args.poll_hz,
                  tasks_offered=len(cases), idle_w=args.idle_w)
    rec_full = R.measure(meter, full_workload, builtin_verifier=full_verify,
                         label=(args.label or "grimoire") + ":full", extra={"path": "full", "backend": backend}, **common)
    p_full = R.write_receipt(rec_full, args.receipts_dir)
    if rec_full["meter_errors"]:
        print(f"Full measurement failed. Receipt {p_full}", file=sys.stderr)
        if args.json:
            print(json.dumps(rec_full))
        return 3
    rec_filt = R.measure(build_meter(args), filt_workload, builtin_verifier=filt_verify,
                         label=(args.label or "grimoire") + ":filtered", extra={"path": "filtered", "backend": backend}, **common)
    p_filt = R.write_receipt(rec_filt, args.receipts_dir)

    cmp = state.get("cmp") or {}
    tf = rec_full["workload"].get("compute_seconds")
    tt = rec_filt["workload"].get("compute_seconds")
    gf, gt = rec_full["results"]["gross_joules"], rec_filt["results"]["gross_joules"]
    nf, nt = rec_full["results"]["net_joules"], rec_filt["results"]["net_joules"]
    if rec_filt["meter_errors"]:
        print(f"Filtered measurement failed. Receipt {p_filt}", file=sys.stderr)
        if args.json:
            print(json.dumps(rec_filt))
        return 3
    passed = bool(cmp) and bg.verification_passed(cmp) and all(
        r["verification"]["passed"] for r in (rec_full, rec_filt))
    quality_flags = {"PLUG_REFRESH_UNVERIFIED", "DURATION_TOO_SHORT_FOR_POLL_RATE", "MANUAL_READING_NEAR_RESOLUTION",
                     "UNKNOWN_DISPLAY_STEP"}
    low_quality = any(w["code"] in quality_flags for r in (rec_full, rec_filt) for w in r["warnings"])
    usable = passed and not low_quality
    comparison = {
        "instrument_version": R.VERSION,
        "benchmark": "grimoire-full-vs-2-input-prefilter",
        "backend": backend,
        "cases": len(cases),
        "audit_reference": "Astra GRIMOIRE audit 27 Dec 2026: 900 width-4 cases, AM cutoff 2.120886, 164 skipped, 0 misses, 18.63% estimated time reduction",
        "verification": cmp,
        "verification_passed": passed,
        "timing": {"full_compute_s": tf, "filtered_compute_s": tt,
                   "time_reduction_pct": round(100.0 * (1 - tt / tf), 3) if tf and tt else None},
        "energy": {
            "meter": rec_full["meter"], "filtered_meter": rec_filt["meter"],
            "uncertainty_j": None,
            "warnings": {k: [w["code"] for w in r["warnings"]]
                         for k, r in (("full", rec_full), ("filtered", rec_filt))},
            "full_gross_joules": gf, "filtered_gross_joules": gt,
            "full_net_joules": nf, "filtered_net_joules": nt,
            "gross_joule_reduction_pct": round(100.0 * (1 - gt / gf), 3) if usable and gf and gt else None,
            "net_joule_reduction_pct": round(100.0 * (1 - nt / nf), 3) if usable and nf and nt and nf > 0 and nt > 0 else None,
        },
        "receipts": {"full": os.path.basename(p_full), "filtered": os.path.basename(p_filt),
                     "full_sha256": rec_full["integrity"]["sha256"], "filtered_sha256": rec_filt["integrity"]["sha256"]},
        "caveats": [
            "Embedding is shared by both paths and excluded from both timings, as in the audit.",
            "Both paths run back to back in one process; the second path may benefit from a warm CPU. Swap order with repeated runs if comparing closely.",
            "Zero observed misses on this set is not a guarantee for other widths, masses or generators.",
        ],
    }
    pc = R.write_receipt(comparison, args.receipts_dir)
    pc_new = os.path.join(args.receipts_dir, os.path.basename(pc).replace("receipt_", "comparison_", 1))
    os.replace(pc, pc_new)

    if args.json:
        print(json.dumps(comparison, indent=2, sort_keys=True))
    else:
        print("\n--- FULL BATCH ---")
        print(R.summary_table(rec_full, p_full))
        print("\n--- 2-INPUT PRE-FILTER ---")
        print(R.summary_table(rec_filt, p_filt))
        print("\n--- COMPARISON ---")
        for k in ("cases", "positives_full", "skipped_by_filter", "missed_positives",
                  "filtered_vs_full_label_disagreements", "full_vs_audit_label_mismatches", "score_vs_audit_mismatches"):
            print(f"  {k:<40} {cmp.get(k)}")
        print(f"  {'verification':<40} {'PASS' if comparison['verification_passed'] else 'FAIL'}")
        print(f"  {'full compute time':<40} {tf} s")
        print(f"  {'filtered compute time':<40} {tt} s")
        print(f"  {'time reduction':<40} {comparison['timing']['time_reduction_pct']} %")
        e = comparison["energy"]
        print(f"  {'gross joules full / filtered':<40} {R._fmt(e['full_gross_joules'])} / {R._fmt(e['filtered_gross_joules'])}")
        print(f"  {'net joules full / filtered':<40} {R._fmt(e['full_net_joules'])} / {R._fmt(e['filtered_net_joules'])}")
        print(f"  comparison receipt: {pc_new}")
    return 0 if comparison["verification_passed"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="instrument.py", description="The Instrument CLI v0.1.1-trial1 - honest joule measurement for verified work")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("probe-meters", help="show which meters this machine can read")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("run", help="measure any command, verified by --verify-cmd")
    add_meter_args(p)
    p.add_argument("--cmd", required=True, help="workload command (run through the shell)")
    p.add_argument("--verify-cmd", help="verifier command; exit 0 = output is correct. Without it nothing counts as verified.")
    p.add_argument("--tasks", type=int, default=1, help="number of verified tasks the command performs when the verifier passes")
    p.add_argument("--cwd")
    p.add_argument("--timeout", type=float)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("bench-grimoire", help="full GRIMOIRE batch vs 2-input pre-filter")
    add_meter_args(p)
    p.add_argument("--cases", type=int, default=None, help="subset size (default: all 900 with numpy, 90 with stdlib only)")
    p.add_argument("--backend", choices=["auto", "numpy", "stdlib"], default="auto")
    p.set_defaults(func=cmd_bench)

    p = sub.add_parser("verify-receipt", help="check a receipt's SHA-256 integrity hash")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_verify)

    args = ap.parse_args(argv)
    if args.command == "bench-grimoire" and args.cases is None:
        args.cases = 900 if (bg.np is not None and args.backend != "stdlib") else 90
    if getattr(args, "tasks", 1) <= 0 or not 1 <= getattr(args, "cases", 1) <= 900:
        ap.error("tasks must be positive and cases must be in 1..900")
    try:
        return args.func(args)
    except M.MeterError as exc:
        print(f"meter error: {exc}", file=sys.stderr)
        print("Measurement incomplete. Check the meter or use --meter none.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
