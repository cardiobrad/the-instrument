# The Instrument CLI v0.1

A small, honest joule-measurement harness. It answers one question:

> **How many joules did this machine spend to produce work that was checked and passed?**

Python 3.8 or newer. **Standard library only** — nothing to `pip install`. Runs on Windows, Linux and macOS. If numpy happens to be installed, the built-in GRIMOIRE benchmark uses it for speed; the answers are the same without it.

## The rules it enforces

1. **Every reading is tagged with what it physically is.**

   | Tier | Label | Backends | What the joules mean |
   |---|---|---|---|
   | 1 | `WALL_METER` | `shelly`, `tasmota` | AC power at the wall socket for everything plugged into it |
   | 2 | `MANUAL_METER` | `manual_wh` | Hand-read register on a Kill-A-Watt (wall) or USB-C inline meter (DC input, tagged `DC_INPUT_NOT_AC_WALL`) |
   | 3 | `SUBSYSTEM_SENSOR` | `rapl`, `nvidia_smi` | **NOT_WALL_POWER** — CPU package only (RAPL) or GPU board only (nvidia-smi) |
   | 0 | `NO_METER` | `none` | No joules. Timing and verified work only; every joule field is `null` |

2. **No meter, no joules.** The tool never estimates or invents energy.
3. **Gross and net are both reported.** Gross = all energy during the run. Net = gross minus the idle baseline × run time. Idle burn is never hidden.
4. **Unverified work gets no joule score.** If the verifier fails, is missing, or the workload crashes, `verified_tasks = 0` and `joules_per_verified_task = null`.
5. **Every run writes a receipt** with the raw timestamped samples, system details, command, verifier result and a SHA-256 integrity hash.

## Quick start

```bash
python3 instrument.py probe-meters
python3 instrument.py bench-grimoire --meter none
python3 instrument.py verify-receipt receipts/receipt_*.json
```

On Windows use `py instrument.py ...` if `python3` is not found.

## Commands

### `probe-meters`
Shows which local sensors exist (RAPL, nvidia-smi). Network plugs are not scanned; give them with `--meter-host`.

### `run` — measure any command

```bash
python3 instrument.py run --meter shelly --meter-host 192.168.1.50 \
  --baseline-s 10 \
  --cmd "python3 my_workload.py --out result.json" \
  --verify-cmd "python3 check_result.py result.json" \
  --tasks 100 --label "my workload"
```

- `--verify-cmd` must exit with code 0 only when the output is correct. Without it the run still happens, but nothing counts as verified.
- `--tasks N` is how many verified tasks the command does when the verifier passes (default 1).
- `--baseline-s` idle window before the run (default 3 s; 10–30 s is better with a 1 Hz plug). `--settle-s` window after (default 2 s, recorded, not counted).
- `--poll-hz` polling rate (defaults: Shelly 2 Hz, Tasmota 1 Hz, RAPL 10 Hz, nvidia-smi 5 Hz).
- Exit code: 0 if verified, 1 if not verified, 3 if the meter could not be read.

### Meters

| Meter | Example |
|---|---|
| Shelly (Gen1 `/status`, Gen2/3 `/rpc/Switch.GetStatus?id=0`, auto-detected) | `--meter shelly --meter-host 192.168.1.50` |
| Tasmota (`/cm?cmnd=Status%208`) | `--meter tasmota --meter-host 192.168.1.51` |
| Manual register, Wh | `--meter manual_wh --manual-start 12.345 --manual-end 12.402 --manual-unit Wh --idle-w 45` |
| Manual register, mWh, USB-C inline | `--meter manual_wh --manual-start 100 --manual-end 350 --manual-unit mWh --manual-scope dc` |
| RAPL (Linux) | `--meter rapl` |
| nvidia-smi | `--meter nvidia_smi` (optionally `--gpu-index 0`) |
| None | `--meter none` |

Conversions: 1 Wh = 3600 J, 1 mWh = 3.6 J. For a manual meter, `--idle-w` (watts measured separately while idle) is needed for net joules. If you omit the manual readings and run in a terminal, it asks for them.

If the plug has a password, add `--meter-user` and `--meter-pass`.

### `bench-grimoire` — the built-in real benchmark

Runs the GRIMOIRE reaction-diffusion batch twice on the audit's fresh width-4 challenge set (900 cases):

- **full**: simulate every case for 500 steps and label it;
- **filtered**: compute the 2-input score `0.35*A + 0.20*M` (amplitude ratio + concentrated mass, averaged over the 70/85/95th percentiles). If it is below the conservative cutoff **2.120886**, skip the simulation and call it negative; otherwise simulate.

Verification passes only if the filter missed **zero** positives, the filtered labels equal the full labels, and both match Astra's recorded audit labels and scores.

```bash
python3 instrument.py bench-grimoire --meter none                 # 900 cases with numpy, 90 without
python3 instrument.py bench-grimoire --meter none --cases 900 --backend stdlib
python3 instrument.py bench-grimoire --meter shelly --meter-host 192.168.1.50 --baseline-s 10
```

It writes three receipts: `receipt_...` for full, `receipt_...` for filtered, and `comparison_...` with timings, skips, misses and (when metered) joule reductions.

### `verify-receipt`

```bash
python3 instrument.py verify-receipt receipts/receipt_20261227T125151475992Z.json
```

Prints `OK` or `FAILED: HASH MISMATCH`. Changing a single byte breaks it. Note: the hash is tamper-*evident*, not tamper-*proof* — someone could edit a receipt and recompute the hash. To make a receipt trustworthy to others, post its hash somewhere you cannot edit later.

## What to buy (UK)

- **Desktop / laptop / workstation at the wall:** a smart plug with a **local** HTTP API so the harness can poll it without the cloud.
  - **Shelly Plug S Gen3 (UK)** or **Shelly Plus Plug UK** — local HTTP, Gen2/3 RPC. Recommended.
  - Any **Tasmota**-flashed plug with energy monitoring (e.g. flashed Athom/Gosund UK plugs) — local HTTP.
  - Check the plug's rating covers the machine (UK plugs are typically 13 A / ~3 kW).
- **Cheap sanity check:** a **Kill-A-Watt-style plug-in energy meter** with a kWh/Wh register, read by hand with `--meter manual_wh`.
- **Small boards (AR-01, microcontrollers, USB-powered devices):** a **USB-C inline power meter** such as the **FNIRSI FNB58** or **FNB48**, which shows mWh. Read start and end by hand, `--manual-scope dc`. This is DC input power, not AC wall power.
- Laptop note: measure with the charger connected and the battery **not charging** if you can (charge limit / battery full), otherwise charging adds energy that is not compute.

Plug setup: put the plug on your own Wi-Fi, give it a fixed IP in the router, open `http://<plug-ip>/rpc/Switch.GetStatus?id=0` (Shelly Gen2/3) or `http://<plug-ip>/status` (Shelly Gen1) or `http://<plug-ip>/cm?cmnd=Status%208` (Tasmota) in a browser and check you see a power value.

## For Bradley (laptop)

```bash
python3 instrument.py probe-meters
python3 instrument.py bench-grimoire --meter none            # timing + verification today
# once a plug arrives:
python3 instrument.py bench-grimoire --meter shelly --meter-host <PLUG_IP> --baseline-s 10
```

Run it three times and compare receipts; one run is an anecdote.

## For @Cavemtech (Ollama / llama.cpp rigs)

The harness measures any command, so wrap the inference run and verify the output.

llama.cpp (fixed prompt, fixed token count, greedy so the output is deterministic):

```bash
python3 instrument.py run --meter shelly --meter-host <PLUG_IP> --baseline-s 15 \
  --cmd "./llama-cli -m model.gguf -p \"Write a haiku about rain\" -n 256 --temp 0 -s 1 > out.txt" \
  --verify-cmd "grep -q . out.txt" --tasks 256 --label "llama.cpp 256 tokens"
```

Ollama:

```bash
python3 instrument.py run --meter shelly --meter-host <PLUG_IP> --baseline-s 15 \
  --cmd "ollama run llama3 \"Explain joules in one sentence\" > out.txt" \
  --verify-cmd "test -s out.txt" --tasks 1 --label "ollama one answer"
```

`grep -q .` / `test -s` only check that *something* came out. For a real score, replace the verifier with a script that checks the answer is correct (for example compares against expected output, or checks an exact token count with `eval_count` from the Ollama API). `--tasks` should be the number of correct outputs (e.g. tokens generated, if that is the unit you compare).

Keep runs long (at least 60 s) by repeating the prompt, keep the model loaded the same way each time, and report the meter tier with every number.

## Files

```
instrument.py        CLI
meters.py            meter backends and honesty tiers
runner.py            baseline / integrate / settle protocol, guardrails, receipts
bench_grimoire.py    GRIMOIRE full vs 2-input pre-filter
data/                900 challenge cases (node positions + audit labels), gzipped JSON
tests/               unittest suite
receipts/            receipts written here by default
RED_TEAM_NOTES.md    measurement traps and what v0.1 does and does not protect against
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```
