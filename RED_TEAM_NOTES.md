# Measurement limits and failure modes

These notes apply to the v0.1 measurement code. A valid receipt can still contain a poor estimate. Check the measurement window, the meter and the verifier before comparing runs.

## 1. Smart-plug aliasing (1 Hz updates)
Most smart plugs refresh power about once per second, and some average over that second. Polling faster than the plug updates just repeats the same value. A run shorter than ~10 s may catch one or two updates, or none at the right moment, so the integral can be badly off.
**v0.1:** warns `DURATION_TOO_SHORT_FOR_POLL_RATE` when a wall-plug run is under 10 s at any polling rate or covers fewer than ten nominal polling intervals. Records requested and achieved poll rates.
**Check:** Repeating workloads for 60 s or more can help with short runs. Even a long run can miss bursts if sampling always falls between them.

### Delayed and cached readings

v0.1 timestamps requests. If a reply arrives late, the recorded time can place a power sample on the wrong side of the workload boundary. In one simulated 30 W, 10.4 s run, the expected energy was 312 J and the delayed estimate was 283 J. This was a software test.

The [meter trial](https://github.com/cardiobrad/the-instrument/tree/meter-trial#measurement-limits) checks request and reply timing. These checks cannot establish when the device last updated its reading. Where possible, compare the integrated samples with the change in the device’s cumulative energy register over the same interval. Agreement between two readings from the same device does not establish calibration.

## 2. Wall vs subsystem
This RAPL driver counts named package domains only. nvidia-smi counts the GPU board. Neither includes the PSU's losses, motherboard, fans, storage, or the other chip. A GPU-only "joules per token" can look several times better than the wall.
**v0.1:** Tier 3 is labelled `NOT_WALL_POWER — CPU PACKAGE ONLY` / `GPU BOARD ONLY`, and every such run carries `SUBSYSTEM_ONLY_NOT_WALL`. Receipts store the tier, so a comparison script can refuse to mix tiers.
**Check:** never put Tier 3 and Tier 1 numbers in the same table without saying so.

## 3. PSU efficiency curve
A PSU is least efficient at very low load and its efficiency changes with load. Idle wall watts already include idle PSU losses; the extra watts under load include extra PSU losses. Net joules at the wall therefore include the PSU, which is correct for "what it costs to run" but means two machines with different PSUs are not comparing chips.
**v0.1:** reports gross and net separately and records the meter scope. It does not try to correct for PSU efficiency.

## 4. Idle baseline errors
Net joules = gross − idle × time. Inflate the idle baseline (leave a download, a compile, a browser video or a model loading running during the baseline) and net joules shrink, even going negative.
**v0.1:** warns `NET_NEGATIVE`; warns `SETTLE_ABOVE_BASELINE` if power after the run stays above the idle baseline; warns `BASELINE_TOO_SHORT` under 2 s. Gross joules are shown when measurable, so a gamed net cannot hide the total.
**Check:** close background work, and use a longer baseline (10–30 s).

## 5. Cache and warm-up effects
A second run can be faster because the model is already loaded, files are in the page cache, or the CPU is already boosted. Comparing a warm filtered run with a cold full run flatters the filter.
**v0.1:** `bench-grimoire` runs full first, then filtered, in one process, and the comparison receipt says so. Both paths share the same embedded fields, and embedding is excluded from both timings, as in the audit.
**Check:** Use a separate harness to run both orders and report the spread. The built-in benchmark runs the full pass first.

## 6. Weak verification
A system can be fast and cheap by producing wrong answers.
**v0.1:** verification is mandatory. Failed, missing or crashed → `verified_tasks = 0`, `joules_per_verified_task = null`. The energy spent is still reported.
**Check:** the verifier is only as good as you write it. `test -s out.txt` proves a file is non-empty, not that the answer is right.

## 7. Manual meter resolution and window
A hand-read register has limited resolution (often 0.001 kWh = 3.6 kJ, or 0.001 Wh on USB meters). Short runs can be smaller than one count. The register also keeps counting between your readings, including time before and after the workload.
**v0.1:** warns `MANUAL_READING_NEAR_RESOLUTION` when the display step is known, and `MANUAL_WINDOW_APPROXIMATE`; tags DC inline meters as not AC wall.

## 8. Receipt integrity
The SHA-256 covers canonical JSON excluding the integrity block. Formatting changes and edits to notes in that block are outside the check.
**Limit:** it is not a signature. Anyone can edit a receipt and recompute the hash. Publish the hash (for example in a post or message) to make later edits detectable by others.

## 9. Laptop battery and charging
On a laptop, wall power includes battery charging, and the battery can supply part of the load. Either breaks the link between wall joules and compute joules.
**Check:** measure with the battery full or charge-limited, plugged in, same brightness and power mode.

## 10. Shared machines and thermal drift
Other processes, thermal throttling and CPU boost change both time and power. A hot machine after a long run draws differently.
**v0.1:** records settle power and warns if it stays above baseline. System metadata (OS, CPU, Python, numpy) is in every receipt.

## 11. GRIMOIRE benchmark specifics
- The audit's 18.63% was an *estimate*: it timed each filter and each simulation once per case and summed scoring time plus the simulations the filter kept. This harness times each whole path as it actually runs, so the percentage can differ.
- Zero observed misses on these 900 width-4 cases is **not** a guarantee for other widths, masses or generators. The audit itself calls the comparison exploratory.
- This is software timing on a CPU. It says nothing about analogue hardware energy.

## 12. Meter failures
A failed meter read returns exit 3. An active or settle failure produces a diagnostic receipt with null energy. A startup failure may leave no receipt.
