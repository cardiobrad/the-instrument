# Planned checks

These experiments are pending. The [Windows trial](benchmarks/windows-celeron-2026-12-31.md) records the initial observation.

- Repeat the 900-case benchmark with alternating pass order. Record background activity, individual timings and variation across runs.
- Review the Windows mock-meter test adjustments and investigate intermittent failures before merging the experimental timing checks.
- Characterise a physical Shelly plug with controlled load changes. Check reading freshness, update intervals and agreement with the cumulative energy register before comparing workload energy.
- Test an offline JavaScript implementation against individual Python case results before trying it on an Android tablet. Report timings separately for each implementation.
