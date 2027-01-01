# GRIMOIRE Windows trial, 31 December 2026

One run of the fixed 900-case challenge used the unchanged [meter-trial source at 815c4fe](https://github.com/cardiobrad/the-instrument/tree/815c4fe073009b404f49a395917a94c6bd6329f0). No physical meter was attached. Energy fields remained null.

| Observed measure | Full pass | Filtered pass |
|---|---:|---:|
| Cases checked | 900 | 900 |
| Simulations run | 900 | 736 |
| Positive cases retained | 519 | 519 |
| Missed positives | 0 | 0 |
| Elapsed compute time (s) | 624.968592 | 474.250885 |

The filter skipped 164 simulations. The filtered pass took 150.718 seconds less, or 24.1% of the full pass time. The full pass ran first and background activity varied. One sequential comparison cannot establish a repeatable speedup or an energy saving. The classification counts apply only to these cases.

The complete command took 1,135.8 seconds including the simulated meter test and both passes. The trial script verified three receipt hashes during execution and then removed the temporary receipts. They cannot be independently rechecked from this summary.

## Repeat the trial on Windows

The recorded system was an HP Stream running Windows 11 Home with an Intel Celeron N4120, 3.82 GiB usable RAM, Python 3.14.4 and NumPy 2.6.0. With Git and that Python version installed, use a fresh directory in PowerShell.

```powershell
git clone https://github.com/cardiobrad/the-instrument.git instrument-windows-trial
cd instrument-windows-trial
git checkout --detach 815c4fe073009b404f49a395917a94c6bd6329f0
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install numpy==2.6.0
.\.venv\Scripts\python.exe check_trial.py --full
```

Compare the counts in `send-back.txt` with the table. Timings will vary. A separate local copy with mock-test adjustments was used for the unit suite. Those changes were absent from the benchmark run.
