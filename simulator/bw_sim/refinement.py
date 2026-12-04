"""
What the iterative refinement buys (results, Sec. iterative refinement).

Same datasets and cycles as ``accuracy`` (sparse at hardware precision), each
estimate compared with a float FFT on exactly the windows that estimate used:

* **single frame** (ablation): no refinement, one frame of Q = 3 windows (frame
  3's windows, i.e. the same data as the refinement's output). K = 24 bins
  uniformly over +/- span in every window; P_max = the maximum bin of each
  window, averaged over the Q windows (linear); P_th = round(P_max) - P_drop;
  edges = outermost crossings of the Q-window averaged spectrum. No bins are
  dedicated to the peak. Reference: the FFT on the same Q windows (peak and
  edges from them, the reference's top-k peak rule). Spans: +/-2 MHz (= f_c/2
  with the nominal f_c = 4 MHz the refinement starts from), +/-3 and +/-4 MHz;
* **refinement, after frame 2** (coarse): frame 2's edges vs the FFT on frame
  2's windows (threshold from frame 1, as the APU);
* **refinement, after frame 3** (fine, the output): vs the FFT on frame 3's
  windows (the reference of Table A).

Columns per dataset: f_max MAPE (cycles with an estimate), failed (no
crossing on a side: the band reaches beyond the bins), M <= M_gt (paper rule,
quarter steps).

Run (from ``thesis/simulator``)::

    python -m bw_sim.refinement               # ~1 min
    python -m bw_sim.refinement --quick
"""

from __future__ import annotations

import argparse
import time

import numpy as np

from .accuracy import DATASETS, HW_GAIN, Dataset, FloatSource, config, cycles
from .apu import (ApuConfig, HwSource, Scene, _peak_from_linear, decimation_fmax,
                  outer_crossings, run_cycle, to_linear, to_units)
from .fft_baseline import fft_reference_float
from .fpga_model import HardwareConfig

MHZ = 1e6
SPANS_HZ = (2.0e6, 3.0e6, 4.0e6)


def single_frame(src, cfg: ApuConfig, span_hz: float, windows):
    """24 bins uniformly over +/-span in each window; P_max = per-window maximum,
    averaged over the windows (linear); edges from the window-averaged spectrum.
    Returns ((f_lo, f_hi), P_max in log units)."""
    f = np.linspace(-span_hz, span_hz, cfg.n_bins)
    units = [np.asarray(src.measure(f, fr, k).log_power, dtype=float) for fr, k in windows]
    peak = float(to_units(np.mean([to_linear(u.max()) for u in units])))
    lin = np.mean([to_linear(u) for u in units], axis=0)
    return outer_crossings(f, to_units(lin), int(round(peak)) - cfg.threshold_drop), peak


def fft_peak(src, cfg: ApuConfig, windows) -> float:
    """The reference's P_max (top-k mean of the averaged N-point spectrum), log units."""
    n = cfg.nperseg
    w = np.hanning(n + 1)[:-1]
    p = np.sort(np.mean([np.abs(np.fft.fft(src.iq(fr, k) * w)) ** 2 for fr, k in windows], axis=0))
    return float(to_units(p[-cfg.peak_k:].mean()))


def run_dataset(ds: Dataset, pairs: int | None) -> list[dict]:
    hw = HardwareConfig(agc_peak=None, fixed_gain=HW_GAIN)
    cfg = None
    rows = []
    for base, fs in cycles(ds, ApuConfig(m_ch=2), pairs):
        cfg = cfg or config(ds, fs)
        q = cfg.m_win
        f1 = [(0, k) for k in range(q)]
        f3 = [(2, k) for k in range(cfg.m_win_edge)]
        src = HwSource(base, fs, hw)
        scene = Scene(fs=fs, f_lo_true=np.nan, f_hi_true=np.nan, centre_true=0.0)
        res = run_cycle(src, scene, cfg)
        # peak error on the float scale (sparse float DFT and FFT share it)
        flt = FloatSource(base, fs)
        res_flt = run_cycle(flt, scene, cfg)
        row = dict(
            f2=None if res.failed else (res.f_left[0], res.f_right[0]),
            f3=None if res.failed else (res.f_left[-1], res.f_right[-1]),
            ref_f2=fft_reference_float(base, cfg, fs, edge_windows=[(1, k) for k in range(q)]),
            ref_f3=fft_reference_float(base, cfg, fs),
            ref_single=fft_reference_float(base, cfg, fs, peak_windows=f3, edge_windows=f3),
            pk_f2=res_flt.peak_units - fft_peak(base, cfg, f1),
            pk_f3=res_flt.peak_units - fft_peak(base, cfg, f1))
        pk_single_ref = fft_peak(base, cfg, f3)
        for span in SPANS_HZ:
            key = f"s{span / MHZ:g}"
            row[key], _ = single_frame(src, cfg, span, f3)
            _, pk = single_frame(flt, cfg, span, f3)
            row["pk_" + key] = pk - pk_single_ref
        rows.append(row)
    return rows


def metrics(ds: Dataset, rows: list[dict], key: str, ref_key: str) -> dict:
    fmax = lambda e: max(abs(e[0]), abs(e[1]))
    valid = lambda e: e is not None and e[0] is not None and e[1] is not None
    rs = [r for r in rows if valid(r[ref_key])]
    ok = [r for r in rs if valid(r[key])]
    fe = np.array([fmax(r[key]) / fmax(r[ref_key]) - 1 for r in ok])
    ms = np.array([decimation_fmax(*r[key], ds.fs_in) for r in ok])
    mg = np.array([decimation_fmax(*r[ref_key], ds.fs_in) for r in ok])
    pk = np.array([r["pk_" + key] for r in rows])
    return dict(n=len(rs), mape=100 * np.abs(fe).mean() if len(fe) else np.nan,
                bias=100 * fe.mean() if len(fe) else np.nan,
                fail=100 * (1 - len(ok) / max(len(rs), 1)),
                safe=100 * np.mean(ms <= mg) if len(ms) else np.nan,
                peak=pk.mean(), peak_sd=pk.std())


METHODS = ([(f"single frame, +/-{s / MHZ:g} MHz", f"s{s / MHZ:g}", "ref_single") for s in SPANS_HZ]
           + [("refinement, frame 2 (coarse)", "f2", "ref_f2"),
              ("refinement, frame 3 (fine)", "f3", "ref_f3")])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--datasets", nargs="*", default=[d.label for d in DATASETS])
    ap.add_argument("--quick", action="store_true", help="4 channel pairs per dataset")
    a = ap.parse_args()
    res = {}
    for ds in DATASETS:
        if ds.label not in a.datasets:
            continue
        t0 = time.time()
        rows = run_dataset(ds, 4 if a.quick else None)
        res[ds.label] = {lab: metrics(ds, rows, k, rk) for lab, k, rk in METHODS}
        print(f"{ds.label}: {len(rows)} cycles in {time.time() - t0:.0f} s", flush=True)
    labs = list(res)
    for what, fmt, unit in (("mape", "{:6.2f}", "f_max MAPE vs FFT on the same windows [%]"),
                            ("bias", "{:+6.2f}", "f_max bias [%] (+ = wider band)"),
                            ("peak", "{:+6.2f}", "P_max - P_max,FFT [dB] (float scale)"),
                            ("peak_sd", "{:6.2f}", "  its SD [dB]"),
                            ("fail", "{:6.1f}", "failed: no crossing on a side [% cycles]"),
                            ("safe", "{:6.1f}", "M <= M_gt [% cycles]")):
        print(f"\n{unit}")
        print(f"{'':32}" + "".join(f"{l:>8}" for l in labs))
        for lab, _, _ in METHODS:
            print(f"{lab:32}" + "".join(f"{fmt.format(res[l][lab][what]):>8}" for l in labs))
    print("\n% --- LaTeX rows: method & f_max MAPE per dataset (failed % in parentheses) ---")
    for lab, _, _ in METHODS:
        cells = []
        for l in labs:
            m = res[l][lab]
            cells.append(f"{m['mape']:.2f}" + (f" ({m['fail']:.0f})" if m["fail"] >= 0.5 else ""))
        print(lab.replace("+/-", "$\\pm$") + " & " + " & ".join(cells) + " \\\\")


if __name__ == "__main__":
    main()
