# The Instrument

**What work passed verification? How many joules did it cost?**

The Instrument is a Python command-line tool for running a workload, checking its output and saving a JSON receipt. You can supply your own command and verifier or replay the bundled GRIMOIRE benchmark.

A receipt records elapsed time and how many tasks passed verification. With a meter, it also records the energy estimate and what the meter covers. Without a meter, the joule fields stay `null`. If verification fails, the run earns no verified tasks and the energy per verified task stays `null`.

## What we have verified

The GRIMOIRE benchmark runs the same 900 cases twice. The first pass simulates every case. The second uses a two-feature filter to skip some simulations. Both passes are checked against the stored labels.

| Fixed challenge | Full pass | Filtered pass |
|---|---:|---:|
| Cases checked | 900 | 900 |
| Simulations run | 900 | 736 |
| Positive cases found | 519 | 519 |
| Missed positives | 0 | 0 |
| Energy at the wall | Unmeasured | Unmeasured |

The filter skipped **164 simulations** on this dataset. The [automated replay](.github/workflows/ci.yml) uses no meter. Whether skipping those simulations saves energy remains an open question. The replay does not test the AR-01 analogue board.

The [Windows trial](benchmarks/windows-celeron-2026-12-31.md) records one run on a Celeron N4120, including the test environment, timings and limitations. See the [roadmap](ROADMAP.md) for planned checks.

## Which version should I use?

- **Main** contains the v0.1 measurement code. Start here to run a workload or reproduce the benchmark. Delayed smart-plug replies can bias the energy estimate without triggering a warning in this version.
- **[Experimental meter trial](https://github.com/cardiobrad/the-instrument/tree/meter-trial#quick-start)** adds reply timing checks and an offline test called `check_trial.py`. It rejects certain delayed readings. A plug can still return a cached value quickly, so the trial suppresses smart-plug energy reduction percentages.

## Try it without a meter

From the repository root, use Python 3.8 or later. The standard library is enough. NumPy is optional and speeds up GRIMOIRE.

| System | Six-case check |
|---|---|
| Windows | `py instrument.py bench-grimoire --meter none --cases 6` |
| Linux or macOS | `python3 instrument.py bench-grimoire --meter none --cases 6` |

To check a saved receipt, replace the example filename with the path printed by your run. On Windows, substitute `py` for `python3` throughout.

```sh
python3 instrument.py verify-receipt receipts/receipt_example.json
```

## Run your own workload

For a generic workload, run trusted commands only. Both command strings go through your shell.

```sh
python3 instrument.py run --meter none --cmd "python3 solve.py" --verify-cmd "python3 check_results.py" --tasks 100 --label batch-A
```

Supply your own scripts. A zero verifier exit status credits **all** declared tasks only if the workload also succeeds. Check the actual outputs, count and freshness. A weak verifier or an inflated task count can invalidate a score. The CLI cannot independently infer task value. With no verifier the run earns zero verified tasks. Use `--cwd`, `--timeout`, `--receipts-dir` or `--json` as needed. JSON mode sends workload stdout to stderr.

## Meter selection

Run `python3 instrument.py probe-meters` to check for local sensors. Pick a meter that covers the part of the system you want to study.

| Tier | Option | What the reading covers |
|---|---|---|
| 1 WALL_METER | shelly, tasmota | Estimated AC energy from power samples at that plug, including other attached loads |
| 2 MANUAL_METER | manual_wh | Hand-read energy register at the specified wall or DC input |
| 3 SUBSYSTEM_SENSOR | rapl, nvidia_smi | Linux CPU package counters or GPU board power. Excludes the rest of the machine |
| 0 NO_METER | none | Timing and verification only |

```sh
python3 instrument.py bench-grimoire --meter shelly --meter-host PLUG_HOST --baseline-s 15 --settle-s 5 --cases 900
python3 instrument.py bench-grimoire --meter tasmota --meter-host PLUG_HOST --cases 900
python3 instrument.py bench-grimoire --meter manual_wh --manual-unit Wh --manual-scope wall --manual-resolution 0.01 --cases 900
python3 instrument.py bench-grimoire --meter rapl --cases 900
```

Use the actual register step for `--manual-resolution` in Wh or mWh. The example assumes a 0.01 Wh display. Read BEFORE and AFTER **each** path. Four prompts cover full and filtered workloads. Benchmark presets are rejected. Single-command runs still accept declared `--manual-start` and `--manual-end` for compatibility. These externally supplied readings cannot establish what the newly launched command consumed. Prefer live prompts. Manual runs skip automatic idle and settle waits. Only pass `--idle-w` if separately measured at the same scope. Human delays affect the gross reading, so manual average watts are withheld and net is approximate.

Shelly supports `--shelly-gen` and `--meter-channel`. Tasmota reads StatusSNS.ENERGY.Power. Use trusted local endpoints. Credentials passed as arguments may appear in process listings or shell history, and HTTP can expose them on the network. RAPL requires readable package-N counters. The driver rejects ambiguous packages and excludes psys and subdomains. It unwraps each package independently, assuming at most one wrap per sample interval and no resets. GPU mode queries nvidia-smi, summing boards unless `--gpu-index` is supplied.

## Reproduce the benchmark

```sh
python3 instrument.py bench-grimoire --cases 900 --backend numpy --meter none --json
```

Use `--backend stdlib` without NumPy. The default case count is 900 with NumPy or 90 with the slower standard library backend. A subset is deterministic. The bundled fixed width-4 challenge has 900 cases. Each path must reproduce the stored binary labels. The two-feature filter uses 0.35 A + 0.20 M with cutoff 2.120886. Scores must agree with the stored reference within 0.0002. Expected full replay counts are 519 positives, 164 simulations skipped and zero missed positives. The cutoff and counts apply to this dataset. They do not establish a universal veto or physical AR-01 performance.

The full batch always runs first. Preparation is shared. Cache, thermal drift and run order can bias timing. The comparison receipt only describes that pair. For energy claims repeat matched trials, control battery state and background activity, and counterbalance order with an independent harness. Compare only like scopes and independently verified outputs.

## Interpreting energy and uncertainty

The timed interval excludes launching the harness, verification, receipt writing and any energy used after the workload finishes. GRIMOIRE also excludes shared field preparation. Account for these costs separately when evaluating the whole process.

- Sampled meters use a 3 s idle window, active workload and 2 s settle window by default. Power uses trapezoids with interpolated boundaries. Counters use interpolated cumulative differences. Timestamps track host requests. Device latency, averaging and internal refresh remain unknown.
- Gross is active-window energy. Net subtracts idle watts times workload seconds. A negative net is a warning. An absent baseline leaves net null. Neither time saved nor simulations skipped gives a joule measurement.
- Aim for at least 60 seconds per path on plugs. Polling at 10 Hz cannot turn a 1 Hz device into a 10 Hz sensor. Wall runs under 10 seconds or fewer than ten nominal polling intervals warn and withhold comparison percentages. A power trace without an active sample is invalid.
- Receipts record sample spacing and leave total uncertainty null because the instrument has no calibrated device model. For manual meters the difference of two readings each rounded to the nearest display step has a worst-case rounding error of one step. This excludes calibration, reading delays and drift. Unknown display resolution or differences under ten counts suppress manual energy reduction percentages.
- Report the distribution of repeated paired differences and the meter accuracy separately. One successful run does not establish savings.

## Receipts and failures

The CLI omits command text, verifier output and meter addresses from new receipts. Review free-form labels, system metadata, readings and timestamps before sharing. Old receipts remain unchanged. A SHA-256 match verifies consistency with the stored digest. Anyone able to edit the file can recompute it. It authenticates neither the instrument nor a measurement.

| Exit | Meaning |
|---|---|
| 0 | Requested check passed, including timing-only runs when selected |
| 1 | Verification failed, was missing, or a receipt hash check failed |
| 2 | Usage error or unavailable requested compute backend |
| 3 | Meter failure or insufficient sample coverage |

Opening and baseline errors can stop before a receipt exists. A failed active or settle read invalidates energy even if work passed. A diagnostic receipt retains samples and null scores. No comparison is issued for a failed meter path. A previous completed path may already have a receipt.

## Run the tests

```sh
python3 -m unittest discover -s tests -v
```

See [RED_TEAM_NOTES.md](RED_TEAM_NOTES.md) for limitations and [LICENSE](LICENSE) for the MIT terms.
