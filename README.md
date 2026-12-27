# The Instrument · offline meter trial

Run this independent software check with Git and Python 3.8 or newer. The test needs no physical meter, account, credentials or package installation. Once cloned it runs offline. This branch is experimental. The public v0.1 release does not include the timing fix.

## Quick start

Clone the trial branch in a terminal.

```sh
git clone --depth 1 --branch meter-trial https://github.com/cardiobrad/the-instrument.git instrument-trial
cd instrument-trial
```

Run **one** command for your system.

| System | Command |
| --- | --- |
| Windows | `py check_trial.py` |
| Linux or macOS | `python3 check_trial.py` |

The simulated meter takes about 27 seconds. The delayed reading should say `reported=None`. That is the expected safeguard. The next check runs six GRIMOIRE cases and verifies three receipt hashes.

Review **send-back.txt** and copy the text to the person who invited you. Include your meter make and model if available. Nothing is uploaded. Save the summary before rerunning because the next run replaces it. Do not share credentials or network details.

For the optional 900-case run, add `--full`. NumPy speeds up that run. See [START-HERE.txt](START-HERE.txt) for the expected counts.

## Measurement limits

The trial records host request and reply times. A read crossing a workload boundary, an active read longer than one polling period, a request gap over two periods overlapping the job or an unbracketed interval invalidates the meter score. These thresholds are conservative engineering choices. If this happens, the CLI records the timing fault and returns exit 3 for an invalid measurement. The result of work verification is retained. No automatic retries are used.

All smart-plug results carry PLUG_REFRESH_UNVERIFIED. Comparator energy reduction percentages for these plugs are disabled in this trial. Where a run passes the timing guard, any power, energy or task-per-joule values are exploratory. A device may reply promptly with a cached reading. Earlier v0.1 receipts lack reply timestamps, so a successful digest check cannot retrospectively clear them.

Use `python timing_sweep.py` for deterministic synthetic traces or `python -m unittest discover -s tests -v` for all checks, including localhost mock meters. These checks do not calibrate real instruments.

## Upstream use and limits

**What work passed verification, and how much energy did the workload use?**

Run a command or replay a fixed GRIMOIRE challenge. The CLI writes a JSON receipt and reports gross joules per verified task when a meter is available. A missing meter leaves joules null. A failed check leaves the score null even if energy was consumed.

This is a software measurement harness. Physical plug accuracy, energy savings and total system cost require separate evidence. The measured interval excludes verification, receipt writing, launch of the harness itself and any post-run energy tail. GRIMOIRE also excludes shared field preparation. Include these costs separately before making end-to-end claims.

## Try it

Use Python 3.8+ with the standard library. NumPy is optional and speeds up GRIMOIRE. On Windows use `py` if `python3` is unavailable. CI runs on Linux.

```sh
python3 instrument.py probe-meters
python3 instrument.py bench-grimoire --meter none --cases 6
python3 instrument.py verify-receipt receipts/*.json
python3 -m unittest discover -s tests -v
```

For a generic workload, run trusted commands only. Both command strings go through your shell.

```sh
python3 instrument.py run --meter none --cmd "python3 solve.py" --verify-cmd "python3 check_results.py" --tasks 100 --label batch-A
```

Supply your own scripts. A zero verifier exit status credits **all** declared tasks only if the workload also succeeds. Check the actual outputs, count and freshness. A weak verifier or an inflated task count can invalidate a score. The CLI cannot independently infer task value. With no verifier the run earns zero verified tasks. Use `--cwd`, `--timeout`, `--receipts-dir` or `--json` as needed. JSON mode sends workload stdout to stderr.

## Meter selection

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

See [RED_TEAM_NOTES.md](RED_TEAM_NOTES.md) for limitations and [LICENSE](LICENSE) for the MIT terms.
