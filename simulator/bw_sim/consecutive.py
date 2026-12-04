"""
How much does the band change from one acquisition to the next, and is the
previous acquisition's decimation factor safe for the current one?

Supports the claim behind iterative refinement: the AFE runs acquisition N
with the decimation factor found in acquisition N-1. Same datasets and cycles
as ``accuracy`` (acquisition N = refinement cycle N: PICMUS transmits
3N..3N+2, TinyProbe A-mode shots 3N..3N+2; every channel pair, consecutive
pairs (N-1, N) of the same pair only).

Two parts:

1. **Stability of the band** (reference only, float FFT on the same windows,
   ``fft_reference_float``): per consecutive pair
   |f_l,N - f_l,N-1|, |f_r,N - f_r,N-1| and |f_max,N - f_max,N-1|, each in %
   of the previous value (as Table A), and how often the reference M
   (paper rule, quarter steps) is unchanged.
2. **Applying the previous estimate** (sparse at hardware precision): M of
   cycle N-1 applied to acquisition N, against the reference M of acquisition
   N: % M_{N-1} <= M_gt,N, rho = mean M_{N-1}/M_gt,N - 1 where it is larger
   (share of the 2x oversampling margin used), and measured aliasing
   (fs_in / M_{N-1} < 2 f_max,gt,N).

Run (from ``thesis/simulator``)::

    python -m bw_sim.consecutive            # ~1 min
    python -m bw_sim.consecutive --latex
"""

from __future__ import annotations

import argparse
import time
from collections import defaultdict

import numpy as np

from .accuracy import DATASETS, HW_GAIN, Dataset, config, cycles
from .apu import ApuConfig, HwSource, Scene, decimation_fmax, run_cycle
from .fft_baseline import fft_reference_float
from .fpga_model import HardwareConfig


def run_dataset(ds: Dataset, pairs: int | None) -> dict[int, list[dict]]:
    """Per channel pair, in acquisition order: reference and sparse edges."""
    hw = HardwareConfig(agc_peak=None, fixed_gain=HW_GAIN)
    cfg = None
    series: dict[int, list[dict]] = defaultdict(list)
    for base, fs in cycles(ds, ApuConfig(m_ch=2), pairs):
        cfg = cfg or config(ds, fs)
        res = run_cycle(HwSource(base, fs, hw),
                        Scene(fs=fs, f_lo_true=np.nan, f_hi_true=np.nan, centre_true=0.0), cfg)
        series[base.c0].append(dict(
            ref=fft_reference_float(base, cfg, fs),
            est=None if res.failed else (res.f_left[-1], res.f_right[-1])))
    return series


def stats(ds: Dataset, series: dict[int, list[dict]]) -> dict:
    valid = lambda e: e is not None and e[0] is not None and e[1] is not None
    fmax = lambda e: max(abs(e[0]), abs(e[1]))
    m = lambda e: decimation_fmax(e[0], e[1], ds.fs_in)
    dl, dr, df, same, prev_m, gt_m, gt_f = [], [], [], [], [], [], []
    for s in series.values():
        for a, b in zip(s[:-1], s[1:]):
            if not (valid(a["ref"]) and valid(b["ref"])):
                continue
            ra, rb = a["ref"], b["ref"]
            dl.append(abs(rb[0] - ra[0]) / abs(ra[0]))
            dr.append(abs(rb[1] - ra[1]) / abs(ra[1]))
            df.append(abs(fmax(rb) - fmax(ra)) / fmax(ra))
            same.append(m(ra) == m(rb))
            if valid(a["est"]):
                prev_m.append(m(a["est"]))
                gt_m.append(m(rb))
                gt_f.append(fmax(rb))
    pm, gm, gf = map(np.array, (prev_m, gt_m, gt_f))
    over = pm > gm
    return dict(
        n=len(df), n_applied=len(pm),
        dl=100 * np.mean(dl), dr=100 * np.mean(dr), df=100 * np.mean(df),
        df_sd=100 * np.std(df), df_p95=100 * np.percentile(df, 95),
        same=100 * np.mean(same),
        safe=100 * np.mean(pm <= gm),
        rho=100 * np.mean(pm[over] / gm[over] - 1) if over.any() else 0.0,
        alias=100 * np.mean(ds.fs_in / pm < 2 * gf))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--datasets", nargs="*", default=[d.label for d in DATASETS])
    ap.add_argument("--quick", action="store_true", help="4 channel pairs per dataset")
    ap.add_argument("--latex", action="store_true", help="also print LaTeX table rows")
    a = ap.parse_args()
    res = {}
    for ds in DATASETS:
        if ds.label not in a.datasets:
            continue
        t0 = time.time()
        res[ds.label] = stats(ds, run_dataset(ds, 4 if a.quick else None))
        print(f"{ds.label}: {time.time() - t0:.0f} s", flush=True)
    labs = list(res)
    rows = [("consecutive pairs", "n", "{:d}"),
            ("|d f_l| [% of f_l,N-1], mean", "dl", "{:.2f}"),
            ("|d f_r| [% of f_r,N-1], mean", "dr", "{:.2f}"),
            ("|d f_max| [% of f_max,N-1], mean", "df", "{:.2f}"),
            ("  SD", "df_sd", "{:.2f}"),
            ("  95th percentile", "df_p95", "{:.2f}"),
            ("M_gt unchanged [%]", "same", "{:.1f}"),
            ("applied: pairs", "n_applied", "{:d}"),
            ("applied: M_N-1 <= M_gt,N [%]", "safe", "{:.1f}"),
            ("applied: rho [%]", "rho", "{:.2f}"),
            ("applied: aliasing [%]", "alias", "{:.1f}")]
    print("\nConsecutive acquisitions (reference: float FFT on the same windows; "
          "applied: sparse M of N-1 at hardware precision vs M_gt of N)")
    print(f"{'':36}" + "".join(f"{l:>8}" for l in labs))
    for name, key, fmt in rows:
        print(f"{name:36}" + "".join(f"{fmt.format(res[l][key]):>8}" for l in labs))
    if a.latex:
        print("\n% --- LaTeX rows (metric & datasets) ---")
        for name, key, fmt in rows:
            print(name + " & " + " & ".join(fmt.format(res[l][key]) for l in labs) + " \\\\")


if __name__ == "__main__":
    main()
