"""
Bandwidth-estimation accuracy and data reduction (results, Sec. accuracy).

Every refinement cycle of a dataset is run three ways and compared with a
floating-point FFT on the same windows:

* ``hw``   : the sparse method at hardware precision (``apu.HwSource`` ->
             ``fpga_model.process_window``: Q2.14 input at a constant gain,
             16-bit phase, Q8.28 accumulator, 18-bit clip, 3*floor(log2));
             the headline;
* ``sys``  : float DFT with the hardware log quantiser (the system model the
             other harness results use);
* ``flt``  : float DFT, no quantisation (algorithm only).

Reference (``fft_baseline.fft_reference_float``): N-point FFT of the same
windows in float, P_max from frame 1 (same top-k rule), edges from the
averaged frame-3 windows, threshold P_max - P_drop in exact dB.

Decimation (paper's rule, ``apu.decimation_fmax``): M = floor_0.25(fs_in /
(4 f_max)), f_max = max(|f_left|, |f_right|), 2x oversampling, the AFE's
quarter-step grid (AFE58JD48: M = 1..63.75 in steps of 0.25). fs_in = the
ADC rate (PICMUS: the virtual AFE's 125 MHz; TinyProbe: 30 MHz).

Columns:
* edge errors vs the reference, |f_est - f_ref| in kHz (median / p95);
* f_max error in % of the reference f_max (mean |.|, and signed mean);
* ``fallback``: % cycles in which frame 3 found no crossing on a side and
  kept frame 2's edge (measured on other transmits than the reference's
  frame-3 windows), and the f_max error without those cycles;
* M: ``safe`` = % cycles with M_sparse <= M_FFT, ``|dM|`` = mean
  |M_sparse/M_FFT - 1|, ``margin`` = worst underestimate of f_max as a
  fraction of what the 2x oversampling tolerates (aliasing at 100 %);
* data reduction: mean M (adaptive), data kept = 1/M of the ADC stream,
  gain vs the M = 4 baseline and vs a static guess f_max = f_c/2 (f_c =
  transducer centre frequency), and that guess's own margin use.

Run (from ``thesis/simulator``)::

    python -m bw_sim.accuracy                     # all datasets, ~minutes
    python -m bw_sim.accuracy --quick             # 4 element pairs per dataset
"""

from __future__ import annotations

import argparse
import time
from dataclasses import dataclass

import numpy as np

from .apu import ApuConfig, HwSource, Scene, decimation_fmax, run_cycle
from .fft_baseline import fft_reference_float
from .fpga_model import BinMeasurement, HardwareConfig
from .picmus_cycle import sparse_dft

MHZ = 1e6
HW_GAIN = 0.25          # constant input gain into Q2.14 (0.5 leaves the accumulator 0 bits)


@dataclass
class Dataset:
    label: str
    kind: str            # "picmus" | "amode"
    name: str
    depth: float         # PICMUS: cm; A-mode: first sample of window 0
    fs_in: float         # ADC rate the decimation factor refers to
    f_c: float           # transducer centre frequency (static guess f_max = f_c/2)


DATASETS = [
    Dataset("CS", "picmus", "contrast_speckle", 0.5, 125e6, 5.208e6),
    Dataset("RD", "picmus", "resolution_distortion", 1.0, 125e6, 5.208e6),
    Dataset("CC", "picmus", "carotid_cross", 0.5, 125e6, 5.208e6),
    Dataset("CL", "picmus", "carotid_long", 0.5, 125e6, 5.208e6),
    Dataset("TP1", "amode", "acquisition_20260423_161428", 232, 30e6, 2.25e6),
    Dataset("TP2", "amode", "acquisition_20260423_123641", 232, 30e6, 2.25e6),
]


class FloatSource:
    """Float DFT, no quantisation: log units = 3*log2|A|^2 (the APU's units)."""

    def __init__(self, base, fs):
        self.base, self.fs = base, fs

    def iq(self, frame, window):
        return self.base.iq(frame, window)

    def measure(self, freq_hz, frame, window):
        f = np.asarray(freq_hz, dtype=float)
        a = sparse_dft(self.base.iq(frame, window), f, self.fs)
        return BinMeasurement(bin_hz=f, log_power=3.0 * np.log2(np.maximum(np.abs(a) ** 2, 1e-300)))


def cycles(ds: Dataset, cfg: ApuConfig, pairs: int | None):
    """(source, fs) for every cycle of every channel pair."""
    if ds.kind == "picmus":
        from . import picmus, picmus_cycle as pc
        ref = pc._reference_for([cfg], ds.name, ds.depth, cfg.nperseg)
        data = picmus.load(ds.name)
        c0s = list(range(0, data.n_elements - cfg.m_ch + 1, cfg.m_ch))
        n_cyc, fs = data.n_angles // 3, ref.fs
        make = lambda a0, c0: pc.PicmusSystemSource(ref, 0, a0=a0, c0=c0)
    else:
        from . import tinyprobe as tp
        ref = tp.amode_reference(ds.name, int(ds.depth), cfg.nperseg, 3, cfg.m_ch)
        c0s = list(range(0, ref.iq.shape[1] - cfg.m_ch + 1, cfg.m_ch))
        n_cyc, fs = ref.iq.shape[0] // 3, ref.fs
        make = lambda a0, c0: tp.AModeSource(ref, a0, c0)
    if pairs is not None:       # spread over the aperture
        c0s = [c0s[i] for i in np.linspace(0, len(c0s) - 1, pairs).round().astype(int)]
    for c0 in c0s:
        for j in range(n_cyc):
            yield make(3 * j, c0), fs


def config(ds: Dataset, fs: float) -> ApuConfig:
    if ds.kind == "amode":
        from .tinyprobe import amode_config
        return amode_config(fs)
    return ApuConfig(m_ch=2)


def run_dataset(ds: Dataset, pairs: int | None) -> dict:
    hw = HardwareConfig(agc_peak=None, fixed_gain=HW_GAIN)
    cfg0 = ApuConfig(m_ch=2)
    rows, n_win, n_sat, n_ovf = [], 0, 0, 0
    cfg = None
    for base, fs in cycles(ds, cfg0, pairs):
        cfg = cfg or config(ds, fs)
        scene = Scene(fs=fs, f_lo_true=np.nan, f_hi_true=np.nan, centre_true=0.0)
        ref = fft_reference_float(base, cfg, fs)
        hws = HwSource(base, fs, hw)
        out = dict(ref=ref)
        for key, src in (("hw", hws), ("sys", base), ("flt", FloatSource(base, fs))):
            res = run_cycle(src, scene, cfg)
            out[key] = None if res.failed else (res.f_left[-1], res.f_right[-1])
            # frame 3 kept frame 2's edge on a side (its cluster had no crossing)
            out[key + "_fb"] = (not res.failed) and (res.f_left[-1] == res.f_left[-2]
                                                     or res.f_right[-1] == res.f_right[-2])
        n_win += hws.windows
        n_sat += hws.saturated
        n_ovf += hws.overflowed
        rows.append(out)
    return dict(rows=rows, windows=n_win, saturated=n_sat, overflowed=n_ovf)


def stats(ds: Dataset, run: dict) -> dict:
    rows = [r for r in run["rows"] if r["ref"][0] is not None and r["ref"][1] is not None]
    out = dict(n=len(run["rows"]), ref_fail=len(run["rows"]) - len(rows),
               sat=100 * run["saturated"] / max(run["windows"], 1),
               ovf=100 * run["overflowed"] / max(run["windows"], 1))
    m = lambda e: decimation_fmax(e[0], e[1], ds.fs_in)
    fmax = lambda e: max(abs(e[0]), abs(e[1]))
    for key in ("hw", "sys", "flt"):
        ok = [r for r in rows if r[key] is not None]
        out[f"{key}_fail"] = len(rows) - len(ok)
        el = np.array([abs(r[key][0] - r["ref"][0]) for r in ok]) / 1e3
        er = np.array([abs(r[key][1] - r["ref"][1]) for r in ok]) / 1e3
        fe = np.array([fmax(r[key]) / fmax(r["ref"]) - 1 for r in ok])
        ms = np.array([m(r[key]) for r in ok])
        mf = np.array([m(r["ref"]) for r in ok])
        out.update({
            f"{key}_l_med": np.median(el), f"{key}_l_p95": np.percentile(el, 95),
            f"{key}_r_med": np.median(er), f"{key}_r_p95": np.percentile(er, 95),
            f"{key}_fmax_mae": 100 * np.mean(np.abs(fe)), f"{key}_fmax_bias": 100 * np.mean(fe),
            f"{key}_safe": 100 * np.mean(ms <= mf), f"{key}_dm": 100 * np.mean(np.abs(ms / mf - 1)),
            f"{key}_over1": 100 * np.mean(ms > mf + 0.25),     # more than one quarter step over
            # underestimate of f_max as a fraction of the tolerated 50 % (2x oversampling)
            f"{key}_margin": 100 * max(0.0, -fe.min()) / 0.5,
            f"{key}_m_mean": ms.mean(), f"{key}_m_fft": mf.mean(), f"{key}_m_sd": ms.std(),
            # data kept = mean over cycles of the per-cycle rate fraction 1/M (not 1/mean(M));
            # the equivalent constant factor is the harmonic mean of M
            f"{key}_kept": np.mean(1.0 / ms), f"{key}_m_harm": 1.0 / np.mean(1.0 / ms),
            f"{key}_n": len(ok),
            f"{key}_l_mae": el.mean(), f"{key}_l_sd": el.std(),
            f"{key}_r_mae": er.mean(), f"{key}_r_sd": er.std(),
            f"{key}_fmax_sd": 100 * np.std(np.abs(fe)),
            f"{key}_fmax_mae_hz": np.mean([abs(fmax(r[key]) - fmax(r["ref"])) for r in ok]),
            f"{key}_fmax_sd_hz": np.std([abs(fmax(r[key]) - fmax(r["ref"])) for r in ok]),
            # edge errors in % of the reference edge's distance from 0 Hz (all
            # edges here lie >= 1.4 MHz from the demodulation frequency)
            f"{key}_l_pct": 100 * np.mean([abs(r[key][0] - r["ref"][0]) / abs(r["ref"][0]) for r in ok]),
            f"{key}_r_pct": 100 * np.mean([abs(r[key][1] - r["ref"][1]) / abs(r["ref"][1]) for r in ok]),
            f"{key}_edge_min": min(min(abs(r["ref"][0]), abs(r["ref"][1])) for r in ok),
            f"{key}_over": 100 * np.mean(ms > mf),
            # share of the 2x oversampling headroom used where M_sparse > M_FFT:
            # aliasing would need M_sparse >= 2 M_FFT, so the use is M_sparse/M_FFT - 1
            f"{key}_use": 100 * np.mean(ms[ms > mf] / mf[ms > mf] - 1) if np.any(ms > mf) else 0.0,
            f"{key}_use_sd": 100 * np.std(ms[ms > mf] / mf[ms > mf] - 1) if np.any(ms > mf) else 0.0,
            # actual aliasing: decimated rate below 2 f_max of the reference spectrum
            f"{key}_alias": 100 * np.mean(ds.fs_in / ms < 2 * np.array([fmax(r["ref"]) for r in ok])),
            f"{key}_fb": 100 * np.mean([r[key + "_fb"] for r in ok]),
            # f_max error over the cycles whose final edges both come from frame 3
            f"{key}_fmax_mae_nofb": 100 * np.mean(np.abs(
                [fe[i] for i, r in enumerate(ok) if not r[key + "_fb"]])),
        })
    ref_fmax = np.array([fmax(r["ref"]) for r in rows])
    m_static = decimation_fmax(-ds.f_c / 2, ds.f_c / 2, ds.fs_in)
    out.update(fmax_ref=ref_fmax.mean(), m_static=m_static,
               static_margin=100 * max(0.0, 1 - (ds.f_c / 2) / ref_fmax.max()) / 0.5)
    return out


def print_tables(res: dict[str, tuple[Dataset, dict]], latex: bool = False) -> None:
    pm = lambda m, sd, f: f"{m:{f}} ± {sd:{f}}"
    print("\nA. Accuracy vs float FFT on the same windows (sparse at hardware precision); "
          "mean absolute error in % of the reference value")
    print(f"{'':5} {'cycles':>7} | {'left edge':>9} {'right edge':>10} {'f_max':>7} | "
          f"{'M_s>M_FFT':>9} {'headroom use':>12} {'aliasing':>8}")
    for lab, (ds, s) in res.items():
        print(f"{lab:5} {s['hw_n']:>7} | {s['hw_l_pct']:>8.2f}% {s['hw_r_pct']:>9.2f}% "
              f"{s['hw_fmax_mae']:>6.2f}% | {s['hw_over']:>8.1f}% {s['hw_use']:>11.2f}% "
              f"{s['hw_alias']:>7.1f}%")
    print("   for the text: SD of the f_max error [%] " + ", ".join(
        f"{lab} {s['hw_fmax_sd']:.2f}" for lab, (ds, s) in res.items()))
    print("   closest reference edge to 0 Hz [MHz]: " + ", ".join(
        f"{lab} {s['hw_edge_min'] / MHZ:.2f}" for lab, (ds, s) in res.items()))
    print("\n   diagnostics: f_max |err| [%] float -> + log quantiser -> hardware; "
          "fallback = frame 3 kept frame 2's edge")
    for lab, (ds, s) in res.items():
        print(f"{lab:5} {s['flt_fmax_mae']:5.2f} -> {s['sys_fmax_mae']:5.2f} -> "
              f"{s['hw_fmax_mae']:5.2f}   bias {s['hw_fmax_bias']:+5.2f}   fallback "
              f"{s['hw_fb']:4.1f} % (err w/o {s['hw_fmax_mae_nofb']:.2f})   >1 step over "
              f"{s['hw_over1']:4.1f} %   sat {s['sat']:.2f} ovf {s['ovf']:.2f} % windows   "
              f"failed {s['hw_fail']}, ref without crossing {s['ref_fail']}")
    pic = {k: v for k, v in res.items() if v[0].kind == "picmus"}
    print("\nB. Data reduction, PICMUS (125 MSPS ADC, 2x oversampling, quarter-step M)")
    print(f"{'':5} {'cycles':>7} {'M':>14} {'kept':>6} {'vs M=4':>7} {'vs M_static':>11}")
    for lab, (ds, s) in pic.items():
        print(f"{lab:5} {s['hw_n']:>7} {pm(s['hw_m_mean'], s['hw_m_sd'], '5.2f'):>14} "
              f"{100 * s['hw_kept']:>5.2f}% {0.25 / s['hw_kept']:>6.2f}x "
              f"{(1 / s['m_static']) / s['hw_kept']:>10.2f}x")
    if pic:
        s0 = next(iter(pic.values()))[1]
        print(f"      baseline M = 4: 25.0 % kept;  static M = {s0['m_static']:g} "
              f"(f_max = f_c/2): {100 / s0['m_static']:.2f} % kept")
    if not latex:
        return
    print("\n% --- LaTeX rows, Table A: dataset & N & MAE_L & MAPE_L & MAE_R & MAPE_R & "
          "MAE_max & MAPE_max & sigma_max & M<=M_gt & margin ---")
    for lab, (ds, s) in res.items():
        print(f"{lab} & {s['hw_n']} & {s['hw_l_mae'] / 1e3:.3f} & {s['hw_l_pct']:.2f} & "
              f"{s['hw_r_mae'] / 1e3:.3f} & {s['hw_r_pct']:.2f} & "
              f"{s['hw_fmax_mae_hz'] / MHZ:.3f} & {s['hw_fmax_mae']:.2f} & "
              f"{s['hw_fmax_sd_hz'] / MHZ:.3f} & {100 - s['hw_over']:.1f} & {s['hw_use']:.2f} \\\\")
    print("% --- Table B, transposed: data kept = mean(1/M); ratios = 1/(4 kept), (1/12)/kept ---")
    labs = list(pic)
    g = lambda k, f: " & ".join(f(pic[l][1]) for l in labs)
    print("Avg. M & " + g("", lambda s: f"${s['hw_m_mean']:.2f} \\pm {s['hw_m_sd']:.2f}$") + " \\\\")
    print("Data kept & " + g("", lambda s: f"{100 * s['hw_kept']:.2f}\\%") + " \\\\")
    print("vs. M=4 & " + g("", lambda s: f"${0.25 / s['hw_kept']:.2f}\\times$") + " \\\\")
    print("vs. M=12 & " + g("", lambda s: f"${(1 / s['m_static']) / s['hw_kept']:.2f}\\times$") + " \\\\")
    print("harmonic-mean M (for reference): " + ", ".join(f"{l} {pic[l][1]['hw_m_harm']:.2f}" for l in labs))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--datasets", nargs="*", default=[d.label for d in DATASETS])
    ap.add_argument("--quick", action="store_true", help="4 channel pairs per dataset")
    ap.add_argument("--pairs", type=int, default=None, help="channel pairs per dataset")
    ap.add_argument("--latex", action="store_true", help="also print LaTeX table rows")
    a = ap.parse_args()
    pairs = 4 if a.quick else a.pairs
    res = {}
    for ds in DATASETS:
        if ds.label not in a.datasets:
            continue
        t0 = time.time()
        run = run_dataset(ds, pairs)
        res[ds.label] = (ds, stats(ds, run))
        print(f"{ds.label}: {len(run['rows'])} cycles in {time.time() - t0:.0f} s", flush=True)
    print_tables(res, latex=a.latex)


if __name__ == "__main__":
    main()
