"""
The full-FFT baseline: what the same estimator would do on an N-point FFT.

The thesis claim (user, 2026-11-17) is equivalence, not optimality: whatever
a bandwidth estimator on a full FFT can do, the 24-bin sparse DFT with
iterative refinement can do too, at zero BRAM. So the reference is a
*method*, not a truth. It sees the same data and applies the same rule:

* the same windows as the cycle: m_win in frame 1, m_win_edge in each of
  frames 2 and 3 (equal data, not equal time; an FFT would have the whole
  spectrum after frame 1 already);
* every window measured on the full N-point grid k*fs/N (N = cfg.nperseg)
  through the *same* source, so on PICMUS the same streaming DFT, Q.56
  accumulator and 3*floor(log2): the FFT path gets the same quantiser. A
  longer frame-3 window is brought back to the frame-1 scale with
  cfg.fine_offset_units, as the APU does;
* per bin, the linear mean over the windows (average-then-max);
* peak: the cycle's own peak rule (``cfg.peak_estimator`` / ``peak_k``) over
  all N bins; threshold = round(peak) - cfg.threshold_drop, as the APU;
* edges: the outermost bins at or above the threshold, log-linear
  interpolation to the neighbour below; BW with ``cfg.guard_frac``, then D.

Whatever the peak rule picks from noise or speckle, the FFT picks it too:
noise is a shared problem, not the sparse method's.

``compare`` gives the headline metrics per cycle: BW vs the FFT's BW, and
whether the decimation factors agree, against two baselines: equal data
(all the cycle's windows) and frame-matched (peak from frame 1's windows,
edges from frame 3's, i.e. the same data the sparse method uses). ``d_over`` (sparse picks a larger D
than the FFT would) is the only disagreement that costs anything: the sparse
method would alias where the FFT would not. ``d_under`` only costs data rate.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np

from .apu import (ApuConfig, _peak_from_linear, max_decimation, outer_crossings,
                  to_linear, to_units)

__all__ = ["FftEstimate", "fft_grid", "fft_estimate", "fft_reference_float", "compare",
           "add_fft_columns", "FFT_COLUMNS"]


@dataclass(frozen=True)
class FftEstimate:
    f_hz: np.ndarray          # the N-point grid, ascending
    units: np.ndarray         # averaged power per bin, log units (frame-1 scale)
    peak_units: float
    threshold: int
    f_lo: float
    f_hi: float
    bw: float                 # before guard_frac
    decimation: int
    clipped: bool             # an edge ran into the end of the grid (no crossing)


def fft_grid(fs: float, n: int) -> np.ndarray:
    """The N-point FFT frequencies, ascending (fftshifted)."""
    return np.fft.fftshift(np.fft.fftfreq(n, 1.0 / fs))


def _windows(cfg: ApuConfig) -> list[tuple[int, int]]:
    return ([(0, k) for k in range(cfg.m_win)]
            + [(fr, k) for fr in (1, 2) for k in range(cfg.m_win_edge)])


def _mean_lin(source, f, cfg, used) -> np.ndarray:
    lin = np.zeros(len(f))
    for fr, k in used:
        u = np.asarray(source.measure(f, fr, k).log_power, dtype=float)
        if fr == 2:
            u = u - cfg.fine_offset_units
        lin += to_linear(u)
    return lin / len(used)


def fft_estimate(source, cfg: ApuConfig, fs: float, matched: bool = False) -> FftEstimate:
    """The baseline on ``source`` (any ``apu.BinSource``) for one cycle.

    ``matched=False`` (equal data): peak and edges from the mean of all the
    cycle's windows. ``matched=True`` (frame-matched): the FFT sees exactly
    what the sparse method uses -- peak from the frame-1 windows, edges from
    the frame-3 windows. Then the only difference left is where the bins are,
    not which transmits/depths the data came from.
    """
    f = fft_grid(fs, cfg.nperseg)
    if matched:
        lin_peak = _mean_lin(source, f, cfg, [(0, k) for k in range(cfg.m_win)])
        lin = _mean_lin(source, f, cfg, [(2, k) for k in range(cfg.m_win_edge)])
    else:
        lin = lin_peak = _mean_lin(source, f, cfg, _windows(cfg))
    units = np.asarray(to_units(lin), dtype=float)

    peak = float(_peak_from_linear(lin_peak, cfg))
    thr = int(round(peak)) - cfg.threshold_drop
    lo, hi = outer_crossings(f, units, thr)
    clipped = lo is None or hi is None
    f_lo = f[0] if lo is None else lo
    f_hi = f[-1] if hi is None else hi
    bw = f_hi - f_lo
    d = max_decimation(bw * (1.0 + cfg.guard_frac), fs)
    return FftEstimate(f_hz=f, units=units, peak_units=peak, threshold=thr,
                       f_lo=float(f_lo), f_hi=float(f_hi), bw=float(bw),
                       decimation=d, clipped=clipped)


def fft_reference_float(source, cfg: ApuConfig, fs: float,
                        peak_windows: Sequence[tuple[int, int]] | None = None,
                        edge_windows: Sequence[tuple[int, int]] | None = None,
                        ) -> tuple[float | None, float | None]:
    """Frame-matched FFT reference in floating point, no quantisation anywhere:
    the N-point FFT of every window (periodic Hann, as the hardware), |X|^2
    averaged per bin (linear), P_max = the cycle's peak rule on the
    ``peak_windows`` (default: frame 1's), P_th = P_max - P_drop without
    rounding, in the APU's log units (3 log2, 1 unit = 1.003 dB, so the drop is
    the same 30.1 dB), edges = the outermost crossings of the averaged
    ``edge_windows`` (default: frame 3's; log-linear interpolation). Windows are
    (frame, window) pairs; needs ``source.iq(frame, window)``. Returns
    (f_lo, f_hi), None for a side without a crossing."""
    n = cfg.nperseg
    w = np.hanning(n + 1)[:-1]                       # periodic Hann
    f = fft_grid(fs, n)
    if peak_windows is None:
        peak_windows = [(0, k) for k in range(cfg.m_win)]
    if edge_windows is None:
        edge_windows = [(2, k) for k in range(cfg.m_win_edge)]

    def mean_pow(used):
        return np.mean([np.abs(np.fft.fftshift(np.fft.fft(source.iq(fr, k) * w))) ** 2
                        for fr, k in used], axis=0)

    db = lambda p: 3.0 * np.log2(np.maximum(p, 1e-300))         # the APU's units
    peak_lin = np.sort(mean_pow(peak_windows))
    k = cfg.peak_k if cfg.peak_estimator == "topk" else \
        {"argmax": 1, "top2": 2, "top3": 3}.get(cfg.peak_estimator, 1)
    p_max = db(peak_lin[-k:].mean())
    return outer_crossings(f, db(mean_pow(edge_windows)), p_max - cfg.threshold_drop)


def compare(res, est: FftEstimate, fs: float, bw_true: float | None = None,
            suffix: str = "") -> dict:
    """Per-cycle columns: the sparse cycle ``res`` against an FFT estimate.

    ``suffix`` tells the baselines apart ("" = equal data, "_m" =
    frame-matched). ``bw_true`` (optional) adds the FFT's own aliasing rate.
    """
    row = dict(bw_fft=est.bw, d_fft=est.decimation, fft_clipped=est.clipped,
               peak_vs_fft_u=np.nan, thr_vs_fft_u=np.nan, bw_vs_fft_pct=np.nan,
               d_match=False, d_over=True, d_under=False)
    if bw_true is not None:
        row["fft_aliased"] = bool(fs / est.decimation < bw_true)
    if not res.failed:      # a failed cycle counts as a disagreement on the risky side
        row.update(
            peak_vs_fft_u=res.peak_units - est.peak_units,
            thr_vs_fft_u=float(res.abs_threshold - est.threshold),
            bw_vs_fft_pct=100.0 * (res.bw[-1] / est.bw - 1.0),
            d_match=res.decimation == est.decimation,
            d_over=res.decimation > est.decimation,
            d_under=res.decimation < est.decimation,
        )
    return {k + suffix: v for k, v in row.items()}


# summary columns: (row key, column name, statistic)
FFT_COLUMNS = tuple(
    (key + sfx, name + tag, stat)
    for sfx, tag in (("", ""), ("_m", "_m"))
    for key, name, stat in (
        ("bw_vs_fft_pct", "vsFFT", "mean"),
        ("bw_vs_fft_pct", "vsFFT_sd", "std"),
        ("bw_vs_fft_pct", "vsFFT_p5", "p5"),
        ("thr_vs_fft_u", "thr_vsFFT", "mean"),
        ("d_match", "D_eq", "pct"),
        ("d_over", "D_gt", "pct"),
        ("d_under", "D_lt", "pct"),
        ("fft_aliased", "fft_alias", "pct"),
    ))


def add_fft_columns(df, rows: Sequence[dict], by: Sequence[str]):
    """Append the FFT-agreement aggregates to a ``sweep.summarise`` frame.

    Percentages (D_eq / D_gt / D_lt, fft_alias) are over all cycles, failed
    ones included (they count as D_gt); BW statistics over completed cycles.
    """
    stats = {"mean": np.mean, "std": np.std, "p5": lambda v: np.percentile(v, 5)}
    for key, name, stat in FFT_COLUMNS:
        out = []
        for _, r in df.iterrows():
            grp = [x for x in rows if all(x[k] == r[k] for k in by) and key in x]
            if stat == "pct":
                v = np.array([x[key] for x in grp], dtype=float)
                out.append(100.0 * v.mean() if v.size else np.nan)
            else:
                v = np.array([x[key] for x in grp if not x["failed"]], dtype=float)
                v = v[np.isfinite(v)]
                out.append(float(stats[stat](v)) if v.size else np.nan)
        df[name] = out
    return df
