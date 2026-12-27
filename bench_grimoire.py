"""Built-in GRIMOIRE benchmark: full reaction-diffusion batch vs the 2-input pre-filter.

Reproduces the audit's fresh width-4 challenge (900 cases, Astra 27 Dec 2026):
  - 64x64 periodic grid, 12 Gaussian seeds of radius 4, Euler dt 0.05, 500 steps
  - dU/dt = D*laplacian(U) + lam*U^2*sin(alpha*U), D=0.12, lam=0.45, alpha=pi, clip >= 0
  - survived = mean squared centred gradient over the last tenth > 1.05 x the first tenth
  - two-feature score = 0.35*A + 0.20*M, A and M averaged over the 70/85/95th percentiles
  - conservative cutoff 2.120886: skip the simulation when the score is below it

Uses numpy when it is installed (same arithmetic, much faster); otherwise pure stdlib.
The case list (node positions + Astra's recorded labels) ships in data/.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data", "grimoire_challenge_width4.json.gz")

N = 64
RADIUS = 4.0
STEPS = 500
DT = 0.05
D = 0.12
LAM = 0.45
ALPHA = math.pi
AM_CUTOFF = 2.120886

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None


def load_cases(path=DATA):
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        blob = json.load(fh)
    return blob


def select_cases(cases, limit=None):
    """Evenly spaced deterministic subset, so a short run still spans all masses/families."""
    if not limit or limit >= len(cases):
        return list(cases)
    step = len(cases) / float(limit)
    return [cases[int(i * step)] for i in range(limit)]


# ---------------------------------------------------------------- numpy path

def _embed_np(nodes):
    field = np.zeros((N, N), dtype=np.float64)
    yy, xx = np.mgrid[0:N, 0:N]
    for x, y, amp in nodes:
        r2 = (xx - x) ** 2 + (yy - y) ** 2
        field += amp * np.exp(-r2 / (2.0 * RADIUS ** 2))
    return field


def _simulate_np(field, steps=STEPS):
    U = field.copy()
    grads = []
    status = "COMPLETE"
    for _ in range(steps):
        max_u = float(np.max(U))
        gx = (np.roll(U, -1, axis=1) - np.roll(U, 1, axis=1)) / 2.0
        gy = (np.roll(U, -1, axis=0) - np.roll(U, 1, axis=0)) / 2.0
        grads.append(float(np.mean(gx ** 2 + gy ** 2)))
        if max_u > 50.0:
            status = "UNSTABLE"
            break
        lap = (np.roll(U, 1, axis=0) + np.roll(U, -1, axis=0) +
               np.roll(U, 1, axis=1) + np.roll(U, -1, axis=1) - 4.0 * U)
        U = U + DT * (D * lap + LAM * U * U * np.sin(ALPHA * U))
        U = np.clip(U, 0.0, None)
    return grads, status


def _dual_np(u):
    a = m = 0.0
    peak = float(u.max())
    for p in np.maximum(np.percentile(u, [70, 85, 95]), 1e-6):
        a += min(peak / p, 5)
        m += float(u[u >= p].sum()) / 5
    return 0.35 * round(a / 3, 4) + 0.2 * round(m / 3, 4)


# ---------------------------------------------------------------- stdlib path

_LEFT = [(j - 1) % N for j in range(N)]
_RIGHT = [(j + 1) % N for j in range(N)]
_UP = [((i - 1) % N) * N for i in range(N)]
_DOWN = [((i + 1) % N) * N for i in range(N)]


def _embed_py(nodes):
    field = [0.0] * (N * N)
    denom = 2.0 * RADIUS ** 2
    exp = math.exp
    for x, y, amp in nodes:
        for i in range(N):
            dy2 = (i - y) ** 2
            base = i * N
            for j in range(N):
                field[base + j] += amp * exp(-(dy2 + (j - x) ** 2) / denom)
    return field


def _simulate_py(field, steps=STEPS):
    U = list(field)
    grads = []
    status = "COMPLETE"
    sin = math.sin
    nn = N * N
    for _ in range(steps):
        g = 0.0
        max_u = max(U)
        new = [0.0] * nn
        for i in range(N):
            b = i * N
            up = _UP[i]
            dn = _DOWN[i]
            for j in range(N):
                k = b + j
                v = U[k]
                jl = b + _LEFT[j]
                jr = b + _RIGHT[j]
                gx = (U[jr] - U[jl]) * 0.5
                gy = (U[dn + j] - U[up + j]) * 0.5
                g += gx * gx + gy * gy
                if max_u > 50.0:
                    continue
                lap = U[up + j] + U[dn + j] + U[jl] + U[jr] - 4.0 * v
                x = v + DT * (D * lap + LAM * v * v * sin(ALPHA * v))
                new[k] = x if x > 0.0 else 0.0
        grads.append(g / nn)
        if max_u > 50.0:
            status = "UNSTABLE"
            break
        U = new
    return grads, status


def _percentile_py(sorted_vals, q):
    n = len(sorted_vals)
    idx = (n - 1) * q / 100.0
    lo = int(math.floor(idx))
    hi = min(lo + 1, n - 1)
    frac = idx - lo
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac


def _dual_py(u):
    a = m = 0.0
    peak = max(u)
    s = sorted(u)
    for q in (70, 85, 95):
        p = max(_percentile_py(s, q), 1e-6)
        a += min(peak / p, 5)
        m += sum(v for v in u if v >= p) / 5
    return 0.35 * round(a / 3, 4) + 0.2 * round(m / 3, 4)


# ---------------------------------------------------------------- shared

def survived(grads, status):
    if status == "UNSTABLE" or len(grads) < 20:
        return False
    n = len(grads)
    window = max(10, n // 10)
    early = sum(grads[:window]) / window
    late = sum(grads[-window:]) / window
    if early <= 1e-12:
        return False
    pct = 100.0 * ((late / early) - 1.0)
    return pct > 5.0


def backend_name(force_stdlib=False):
    return "numpy" if (np is not None and not force_stdlib) else "stdlib"


def prepare(cases, force_stdlib=False):
    """Embed all cases once (common to both paths, excluded from both timings, as in the audit)."""
    use_np = np is not None and not force_stdlib
    fields = []
    for c in cases:
        fields.append(_embed_np(c["nodes"]) if use_np else _embed_py(c["nodes"]))
    return fields


def run_full(fields, force_stdlib=False):
    use_np = np is not None and not force_stdlib
    sim = _simulate_np if use_np else _simulate_py
    labels = []
    for f in fields:
        g, st = sim(f)
        labels.append(survived(g, st))
    return labels


def run_filtered(fields, force_stdlib=False, cutoff=AM_CUTOFF):
    use_np = np is not None and not force_stdlib
    sim = _simulate_np if use_np else _simulate_py
    dual = _dual_np if use_np else _dual_py
    decisions = []
    for f in fields:
        score = dual(f)
        if score < cutoff:
            decisions.append({"score": score, "skipped": True, "label": False})
        else:
            g, st = sim(f)
            decisions.append({"score": score, "skipped": False, "label": survived(g, st)})
    return decisions


def digest_labels(labels):
    return hashlib.sha256(",".join("1" if x else "0" for x in labels).encode()).hexdigest()


def compare(cases, full_labels, filtered):
    """Equivalence and zero-miss check."""
    n = len(cases)
    ref = [bool(c["ref_y"]) for c in cases]
    filt_labels = [d["label"] for d in filtered]
    skipped = [d["skipped"] for d in filtered]
    misses = sum(1 for i in range(n) if skipped[i] and full_labels[i])
    disagree = sum(1 for i in range(n) if filt_labels[i] != full_labels[i])
    ref_mismatch = sum(1 for i in range(n) if full_labels[i] != ref[i])
    score_mismatch = sum(1 for i in range(n) if abs(filtered[i]["score"] - cases[i]["ref_am"]) > 2e-4)
    positives = sum(full_labels)
    return {
        "cases": n,
        "positives_full": positives,
        "skipped_by_filter": sum(skipped),
        "simulated_by_filter": n - sum(skipped),
        "missed_positives": misses,
        "filtered_vs_full_label_disagreements": disagree,
        "full_vs_audit_label_mismatches": ref_mismatch,
        "score_vs_audit_mismatches": score_mismatch,
        "zero_miss": misses == 0,
        "equivalent": disagree == 0,
        "matches_audit": ref_mismatch == 0 and score_mismatch == 0,
        "full_labels_sha256": digest_labels(full_labels),
        "filtered_labels_sha256": digest_labels(filt_labels),
    }


def verification_passed(cmp):
    return bool(cmp["zero_miss"] and cmp["equivalent"] and cmp["matches_audit"])
