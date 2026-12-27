"""Deterministic synthetic wall-power stress test. No device or network."""
import csv
from itertools import product
from pathlib import Path
import sys
from runner import integrate_window, timing_faults


def simulate(hz, duration, phase, delay, refresh, sensor_phase):
    # Exact step power of 30 W during the workload and 10 W otherwise.
    # Keep the polling grid separate from the optional cached sensor grid.
    period = 1/hz
    windows, trace = [], []
    # First poll is before the job. All read delays are confined to active.
    t = (phase - 2) * period
    late = False
    while t < duration + 3 * period:
        dt = 0
        if not late and duration - 1.4 <= t < duration:
            dt = delay
            late = True
        reply = t + dt
        windows.append((t, reply))
        sampled = reply
        if refresh:
            epoch = sensor_phase * refresh
            sampled = epoch + ((reply - epoch) // refresh) * refresh
        trace.append((t, 30 if 0 <= sampled < duration else 10))
        t += max(period, dt)
    expected = duration * 30
    gross = integrate_window(trace, 0, duration)
    faults = timing_faults(windows, 0, duration, period)
    assert late
    return dict(poll_hz=hz, duration=duration, phase=phase, delay_s=delay,
                refresh_s=refresh, sensor_phase=sensor_phase, expected_j=expected,
                unguarded_j=round(gross,6), error_pct=round(100*(gross/expected-1),5),
                flags='|'.join(sorted({x['error'] for x in faults})),
                guarded_j=None if faults else round(gross,6))


def main():
    rows = []
    for hz, length, ph, delay in product([1, 2, 5, 10], [10.4, 60.4],
                                         [.05,.25,.45,.65,.85], [0,.05,.25,.8,1.55]):
        rows.append(simulate(hz,length,ph,delay,0,0))
        for refresh, epoch in product([.5,1,2],[.1,.3,.5,.7,.9]):
            rows.append(simulate(hz,length,ph,delay,refresh,epoch))
    output = Path(sys.argv[1] if len(sys.argv)>1 else 'synthetic_sweep.csv')
    with output.open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=rows[0])
        w.writeheader()
        w.writerows(rows)
    print('synthetic traces:',len(rows))
    for label,subset in [
        ('immediate fresh data',[r for r in rows if not r['refresh_s'] and not r['delay_s']]),
        ('1.55 s delay',[r for r in rows if r['delay_s']==1.55]),
        ('all traces',[r for r in rows]),
        ('prompt reply, 1 s cache, 10.4 s job',[r for r in rows if r['refresh_s']==1 and not r['delay_s'] and r['duration']==10.4]),
        ('prompt reply, 1 s cache, 60.4 s job',[r for r in rows if r['refresh_s']==1 and not r['delay_s'] and r['duration']==60.4]),
        ('prompt reply, 2 s cache, 10.4 s job',[r for r in rows if r['refresh_s']==2 and not r['delay_s'] and r['duration']==10.4])]:
        kept=[r for r in subset if not r['flags']]
        print(label,'n',len(subset),'rejected',len(subset)-len(kept),
              'kept over 3% absolute error',sum(abs(r['error_pct'])>3 for r in kept),
              'worst kept absolute %',max((abs(r['error_pct']) for r in kept),default=None))
    assert all(r['flags'] for r in rows if r['delay_s']==1.55)
    assert all(not r['flags'] for r in rows if not r['delay_s'])
    assert any(not r['flags'] and abs(r['error_pct'])>3 and not r['delay_s'] for r in rows)


if __name__ == '__main__':
    main()
