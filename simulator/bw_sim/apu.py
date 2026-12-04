"""
APU side: bin placement, peak and edge estimation, and the three-phase cycle.

Hard rule
---------
Every estimator in this module takes ``FpgaReport`` objects and nothing else.
The APU never sees the full 24-bin spectrum -- only the slices the FPGA sends
across the interface. Anything that reaches past that boundary invalidates the
study, so the full ``WindowResult`` stays inside ``run_cycle`` and is never
handed to an estimator.

The APU *does* legitimately know the bin frequencies, because it wrote the
``freq_steps`` registers itself. Indices therefore suffice on the wire.

The cycle
---------
``PEAK``  (frame 1): a tight cluster of all 24 bins around the current centre
            estimate, measured over ``m_win`` windows of the same frame. The
            FPGA reports a slice per window; the APU averages the bins (linear
            domain), takes the peak and writes ``abs_threshold`` to the FPGA.
``EDGE 1``(frame 2): coarse brackets around the prior edge estimates plus an
            optional drift guard at the centre, over ``m_win_edge`` windows.
            The APU interpolates each crossing in the log domain.
``EDGE 2``(frame 3): the same with narrowed brackets, giving the final estimate.

Then: bandwidth, a conservative guard margin, and the decimation factor.

Window, frame, cycle
--------------------
A *window* is one sparse-DFT evaluation: the FPGA accumulates the 24 bins over
one stretch of ``nperseg`` samples and emits its reports. A *frame* is one
acquisition (one transmit/receive); its windows are consecutive segments of
it, back to back in depth, all on the **same** bin set -- averaging the same
bins over windows is what reduces the speckle scatter (and averaging channels
reduces thermal noise). The APU rewrites ``freq_steps`` only *between* frames,
so a phase that needs new bins needs a new frame. A *cycle* is three frames:

    frame 1  PEAK         m_win windows       (default 3)
    frame 2  EDGE coarse  m_win_edge windows  (default 1)
    frame 3  EDGE fine    m_win_edge windows  (default 1)

ending in one decimation factor. Consequence on real data (no TGC): the
windows of a frame sit at successive depths, so their level drops and their
spectrum shifts slightly across the frame; the threshold from frame 1 is
applied to frames 2-3 at the corresponding depths. The synthetic model has
none of that yet -- every (frame, window) is an independent draw at one level.

Where the bins come from
------------------------
``run_cycle`` asks a ``BinSource`` for "these bin frequencies in window k of
frame f"
and gets back a ``BinMeasurement`` / ``WindowResult``; it never touches a
signal itself. Two sources exist:

* ``synthetic_signal.SyntheticSource``: the frequency-domain model, with no DFT.
  This is the current workhorse.
* ``FpgaSource``: pre-drawn time-domain windows (PICMUS) through the
  bit-exact pipeline. Passing a plain array to ``run_cycle`` wraps it in one,
  so ``sweep.py`` works unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal, Protocol, Sequence

import numpy as np

from .fpga_model import (
    BinMeasurement,
    FpgaReport,
    HardwareConfig,
    WindowResult,
    bin_frequencies,
    edge_reports,
    full_report,
    peak_report,
    process_window,
    slice_report,
    edge_reports_system,
)

__all__ = [
    "ApuConfig",
    "CycleResult",
    "to_linear",
    "to_units",
    "estimate_peak",
    "interpolate_edge",
    "combine_crossings",
    "max_decimation",
    "Scene",
    "BinSource",
    "FpgaSource",
    "run_cycle",
]

PeakEstimator = Literal["argmax", "top2", "top3", "topk", "offset"]
PeakSlice = Literal["fixed", "argmax", "all"]
EdgeSlice = Literal["fixed", "crossing", "all"]
EdgeEstimator = Literal["loglinear", "lsq"]
EdgeCombine = Literal["interp_mean", "inv_dist"]
FineLayout = Literal["spine", "edges_only"]
EdgeFinder = Literal["argmax", "system"]
PeakUpdate = Literal["none", "ema", "median"]


@dataclass(frozen=True)
class ApuConfig:
    """One point in the design space."""

    # --- averaging -------------------------------------------------------
    m_ch: int = 1                       # coherently averaged elements (AFE + FPGA)
    m_win: int = 3                      # consecutive windows combined in PEAK
    m_win_edge: int = 3                 # consecutive windows combined per EDGE phase
                                        # (>= 2 needed to match the FFT, CLAUDE.md)

    # --- interface widths ------------------------------------------------
    n_peak: int = 5                     # bins reported in PEAK mode
    n_edge: int = 2                     # bins reported per edge

    # --- estimators ------------------------------------------------------
    peak_slice: PeakSlice = "all"       # fixed slice, one tracking the argmax, or
                                        # "all": every bin, every window (24 x 8 bit)
    peak_estimator: PeakEstimator = "topk"
    peak_k: int = 3                     # "topk": mean of the k largest averaged bins
    edge_slice: EdgeSlice = "all"       # "all": every bin, every window (as frame 1),
                                        # the APU averages per bin, then crosses (the
                                        # FFT rule). Comparison points only:
                                        # "crossing" = the RTL, per window scan outward,
                                        # report the pair bracketing the threshold;
                                        # "fixed" = static slices
                                        # the pair that brackets the threshold
    edge_estimator: EdgeEstimator = "loglinear"
    edge_combine: EdgeCombine = "interp_mean"   # crossing mode: how windows combine
    edge_finder: EdgeFinder = "argmax"  # crossing mode: "argmax" = scan from the
                                        # strongest bin (or the edges_only anchor);
                                        # "system" = the complete system model's
                                        # finders: scan from the bin nearest 0 Hz,
                                        # its exact tie rules (edge_reports_system)
    inv_dist_eps: float = 1.0           # inv_dist: weight = 1 / (|P - thr| + eps), units
    peak_update: PeakUpdate = "none"
    ema_alpha: float = 0.3              # weight of the PEAK-phase measurement

    # --- bin allocation --------------------------------------------------
    n_bins: int = 24
    n_coarse: int = 8                   # coarse spine spanning the band, EDGE phases
    n_center: int = 0                   # width of the drift-guard slice (0 = none)
    peak_half_span_hz: float = 1.5e6    # frame-1 cluster: n_bins evenly over
                                        # centre +/- this. A heuristic, not
                                        # derived from any signal property
    delta_f_coarse: float = 0.75e6      # EDGE-1 bracket half-span [Hz]
    delta_f_fine: float = 0.25e6        # EDGE-2 bracket half-span [Hz]
    fine_layout: FineLayout = "edges_only"  # frame 3: "spine" = coarse spine + 2 brackets
                                        # (as frame 2); "edges_only" = no spine, all
                                        # n_bins split between the two edges (12 + 12)

    # --- priors: system-only, nothing from the signal ---------------------
    # Frame 1 is centred at 0 Hz baseband = the demodulation frequency, a choice
    # of the system, not a property of the signal. Frame 2's starting edges are
    # a nominal band +/- bw_nominal_hz / 2 around that centre (a datasheet-type
    # number). The truth never reaches the APU.
    bw_nominal_hz: float = 4.0e6

    # --- robustness knobs: extra error on top of the system priors --------
    centre_offset_hz: float = 0.0       # shifts the centre (frame 1 and the spine)
    # extra error of the frame-2 starting edges, per side, signed: + = outward
    # (guess wider), - = inward (narrower), added to the nominal band
    prior_err_left_hz: float = 0.0
    prior_err_right_hz: float = 0.0
    guard_frac: float = 0.0             # fractional widening of the final BW
    threshold_drop: int = 30            # units below the peak (1 unit ~ 1 dB)
    # window length (samples) of frames 1-2, and of frame 3 (None = the same).
    # A longer frame-3 window zooms in on the edges (finer resolution, less
    # Hann leakage). Its bin powers come out higher by sum(w_fine^2)/sum(w^2)
    # (= nperseg_fine/nperseg for a periodic Hann) for any noise-like signal,
    # so the APU raises frame 3's threshold by fine_offset_units. The source
    # must use the same lengths (picmus_cycle does; the synthetic model has no
    # window length and ignores them).
    nperseg: int = 256
    nperseg_fine: int | None = None

    @property
    def fine_offset_units(self) -> int:
        """Frame-3 threshold offset in log units for the longer window."""
        if self.nperseg_fine is None or self.nperseg_fine == self.nperseg:
            return 0
        return int(round(3.0 * np.log2(self.nperseg_fine / self.nperseg)))

    def windows_needed(self) -> int:
        return self.m_win + 2 * self.m_win_edge


@dataclass
class CycleResult:
    """Everything one refinement cycle produced, for the metrics layer."""

    peak_units: float
    abs_threshold: int
    f_left: list[float]          # one entry per EDGE phase
    f_right: list[float]
    bw: list[float]
    bw_true: float
    decimation: int
    aliased: bool
    peak_truth_units: float
    failed: bool = False
    reason: str = ""
    overflowed: bool = False     # an accumulator wrapped in some window of the cycle


# ---------------------------------------------------------------------------
# log-domain helpers (1 unit of 3*log2 is 0.997 dB)
# ---------------------------------------------------------------------------

def to_linear(units) -> np.ndarray:
    return 2.0 ** (np.asarray(units, dtype=float) / 3.0)


def to_units(linear) -> np.ndarray:
    return 3.0 * np.log2(np.maximum(np.asarray(linear, dtype=float), 1e-300))


def _harmonic(n: int) -> float:
    return float(sum(1.0 / i for i in range(1, n + 1)))


# ---------------------------------------------------------------------------
# bin placement
# ---------------------------------------------------------------------------

def place_peak_bins(centre_hz: float, cfg: ApuConfig) -> np.ndarray:
    """All n_bins evenly over centre +/- cfg.peak_half_span_hz (a heuristic)."""
    half = cfg.peak_half_span_hz
    return np.linspace(centre_hz - half, centre_hz + half, cfg.n_bins)


def place_edge_bins(centre_hz: float, f_left: float, f_right: float,
                    delta_f: float, cfg: ApuConfig, spine: bool = True) -> np.ndarray:
    """Coarse spine across the band plus a bracket around each edge estimate.

    The spine is not optional. The threshold crossings are found by scanning
    outward from the strongest bin, so the bin set has to contain the peak
    region; brackets alone leave the edge finder with nothing to scan from and
    no anchor if the prior edge estimate is wrong by more than ``delta_f``.
    This mirrors the deployed layout (coarse survey + two fine clusters).
    """
    if not spine:
        # every bin on the edges: n_bins/2 per side, +/-delta_f around each
        n_side = cfg.n_bins // 2
        return np.unique(np.concatenate([
            np.linspace(f_left - delta_f, f_left + delta_f, n_side),
            np.linspace(f_right - delta_f, f_right + delta_f, cfg.n_bins - n_side),
        ]))
    n_coarse = max(2, cfg.n_coarse)
    n_side = (cfg.n_bins - n_coarse) // 2
    span = 1.15 * max(abs(f_right - centre_hz), abs(centre_hz - f_left))
    parts = [
        np.linspace(centre_hz - span, centre_hz + span, n_coarse),
        np.linspace(f_left - delta_f, f_left + delta_f, n_side),
        np.linspace(f_right - delta_f, f_right + delta_f,
                    cfg.n_bins - n_coarse - n_side),
    ]
    return np.unique(np.concatenate(parts))


# ---------------------------------------------------------------------------
# peak estimation -- operates on FpgaReport only
# ---------------------------------------------------------------------------

def _peak_from_linear(values: np.ndarray, cfg: ApuConfig) -> float:
    """Collapse a slice of linear bin powers to one peak level, in units."""
    v = np.sort(np.asarray(values, dtype=float))
    if cfg.peak_estimator == "argmax":
        return float(to_units(v[-1]))
    if cfg.peak_estimator == "top2":
        return float(to_units(v[-2:].mean()))
    if cfg.peak_estimator == "top3":
        return float(to_units(v[-3:].mean()))
    if cfg.peak_estimator == "topk":
        return float(to_units(v[-max(1, cfg.peak_k):].mean()))
    if cfg.peak_estimator == "offset":
        # E[max of N iid exponentials] = H_N * mean, so subtract 3*log2(H_N).
        # A property of the statistics, not of the transducer: no calibration.
        return float(to_units(v[-1]) - 3.0 * np.log2(_harmonic(len(v))))
    raise ValueError(f"unknown peak_estimator {cfg.peak_estimator!r}")


def estimate_peak(reports: Sequence[FpgaReport], cfg: ApuConfig) -> float:
    """Peak level in log units from the PEAK-mode reports of m_win windows.

    ``fixed``  : the same bins every window, so accumulate per bin index in the
                 linear domain, then collapse -- average-then-max, which
                 removes most of the upward max bias.
    ``argmax`` : the slice moves with the realisation, so per-bin averaging is
                 meaningless; collapse each window, then average the results --
                 max-then-average, which keeps the bias. Kept as a comparison
                 point, not as a recommendation.
    """
    if not reports:
        raise ValueError("no PEAK reports")

    if cfg.peak_slice == "argmax":
        per_window = [to_linear(_peak_from_linear(to_linear(r.log_pwr), cfg))
                      for r in reports]
        return float(to_units(np.mean(per_window)))

    acc: dict[int, list[float]] = {}
    for rep in reports:
        for idx, val in zip(rep.bin_idx, rep.log_pwr):
            acc.setdefault(int(idx), []).append(float(to_linear(val)))
    means = np.array([np.mean(v) for _, v in sorted(acc.items())])
    return _peak_from_linear(means, cfg)


def combine_peak(measurements: Sequence[tuple[float, str]], cfg: ApuConfig) -> float:
    """Combine the PEAK-phase measurement with any drift-guard measurements.

    ``none``   : trust the PEAK phase only. The cycle re-acquires from scratch
                 every time, so nothing is ever stale by more than one cycle --
                 this is the baseline, and it needs no tuning.
    ``ema``    : fixed-weight blend, PEAK phase weighted ``ema_alpha``.
    ``median`` : median of all measurements; no parameters at all.
    """
    vals = [v for v, _ in measurements]
    if cfg.peak_update == "none" or len(vals) == 1:
        return float(vals[0])
    if cfg.peak_update == "median":
        return float(np.median(vals))
    if cfg.peak_update == "ema":
        est = vals[0]
        for v in vals[1:]:
            est = cfg.ema_alpha * est + (1.0 - cfg.ema_alpha) * v
        return float(est)
    raise ValueError(f"unknown peak_update {cfg.peak_update!r}")


# ---------------------------------------------------------------------------
# edge estimation -- operates on FpgaReport only
# ---------------------------------------------------------------------------

def _average_reports(reports: Sequence[FpgaReport]) -> FpgaReport:
    """Average several reports of the *same* bins, in the linear domain.

    Averaging before the crossing is located is what removes the first-crossing
    bias, exactly as averaging before the maximum removes the max bias.
    Averaging the quantised log values also dithers the 3-unit step down to
    3/M, so the interpolation gets finer input for free.
    """
    first = reports[0]
    if any(r.bin_idx != first.bin_idx for r in reports):
        raise ValueError("can only average reports covering identical bins")
    lin = np.mean([to_linear(r.log_pwr) for r in reports], axis=0)
    return FpgaReport(first.mode, first.bin_idx, tuple(float(v) for v in to_units(lin)))


def interpolate_edge(report: FpgaReport, bin_hz: np.ndarray,
                     threshold: float, cfg: ApuConfig) -> float:
    """Frequency at which the reported slice crosses the threshold [Hz].

    ``loglinear`` : straight line through the two bins that bracket the
                    crossing -- what the APU does today.
    ``lsq``       : least-squares line through all reported points, solved for
                    the threshold. Only differs when n_edge >= 3.
    """
    f = np.array([bin_hz[i] for i in report.bin_idx], dtype=float)
    lp = np.array(report.log_pwr, dtype=float)
    order = np.argsort(f)
    f, lp = f[order], lp[order]
    f_lo, f_hi = f[0], f[-1]
    span = f_hi - f_lo

    if cfg.edge_estimator == "lsq" and len(f) >= 3:
        slope, intercept = np.polyfit(f, lp, 1)
        # a near-flat fit sends the solution to infinity; require the slope to
        # be steep enough that the fitted line spans the threshold inside the
        # reported bins, and keep the result within one span of them
        if slope != 0:
            f_hat = (threshold - intercept) / slope
            if f_lo - span <= f_hat <= f_hi + span:
                return float(f_hat)

    # adjacent pairs that bracket the threshold; take the one nearest the slice
    # centre rather than the first found. Scanning from one end and stopping at
    # the first crossing is what produces the inward bias -- a noisy bin that
    # dips early would otherwise decide the answer.
    centre = 0.5 * (f_lo + f_hi)
    best, best_d = None, np.inf
    for a in range(len(f) - 1):
        lo, hi = sorted((lp[a], lp[a + 1]))
        if lo <= threshold <= hi:
            mid = 0.5 * (f[a] + f[a + 1])
            if abs(mid - centre) < best_d:
                best_d = abs(mid - centre)
                if lp[a + 1] == lp[a]:
                    best = mid
                else:
                    t = (threshold - lp[a]) / (lp[a + 1] - lp[a])
                    best = f[a] + t * (f[a + 1] - f[a])
    if best is not None:
        return float(best)

    # no bracket in the slice: fall back to the nearest reported bin
    return float(f[int(np.argmin(np.abs(lp - threshold)))])


def combine_crossings(reports: Sequence[FpgaReport | None], bin_hz: np.ndarray,
                      threshold: float, cfg: ApuConfig) -> tuple[float | None, list]:
    """One edge frequency from the per-window crossing reports of a frame.

    Each window's report is the pair (or n_edge slice) the FPGA found by
    scanning outward to the threshold crossing; the bins can differ between
    windows, so the windows are combined in *frequency*, not in power.

    ``interp_mean`` : per window, log-linear interpolation inside the pair,
                      then the mean over windows. Interpolation is itself an
                      inverse-distance weighting within the pair:
                      f = (f_a*d_b + f_b*d_a) / (d_a + d_b), d = |P - thr|.
    ``inv_dist``    : pool every reported bin of every window; weighted mean
                      of their frequencies, weight 1 / (|P - thr| + eps).
                      A bin that sits near the threshold in several windows
                      dominates.

    Windows with no crossing on this side (``None``) are skipped. Returns
    (estimate or None, per-window crossing frequencies for diagnostics).
    """
    valid = [r for r in reports if r is not None]
    per_window = [None if r is None else interpolate_edge(r, bin_hz, threshold, cfg)
                  for r in reports]
    if not valid:
        return None, per_window
    if cfg.edge_combine == "interp_mean":
        return float(np.mean([f for f in per_window if f is not None])), per_window
    if cfg.edge_combine == "inv_dist":
        f = np.array([bin_hz[i] for r in valid for i in r.bin_idx], dtype=float)
        p = np.array([v for r in valid for v in r.log_pwr], dtype=float)
        w = 1.0 / (np.abs(p - threshold) + cfg.inv_dist_eps)
        return float(np.sum(w * f) / np.sum(w)), per_window
    raise ValueError(f"unknown edge_combine {cfg.edge_combine!r}")


def outer_crossings(f: np.ndarray, u: np.ndarray, threshold: float,
                    split_hz: float | None = None) -> tuple[float | None, float | None]:
    """Outermost threshold crossings of an averaged spectrum (``f`` ascending).

    Left edge: the lowest bin at or above the threshold, interpolated
    log-linearly to its lower neighbour; right edge mirrored. This is the
    full-FFT rule (``fft_baseline``). With ``split_hz`` each side only looks at
    its own bins (below / above the split), so a side whose bins are all
    below the threshold cannot interpolate across the gap between the two
    edge groups. A side with no bin above the threshold, or whose outermost
    bin is still above it (the edge lies beyond the bins), has no crossing:
    ``None``.
    """
    f = np.asarray(f, dtype=float)
    u = np.asarray(u, dtype=float)

    def interp(a, b):
        if u[b] == u[a]:
            return float(0.5 * (f[a] + f[b]))
        return float(f[a] + (threshold - u[a]) / (u[b] - u[a]) * (f[b] - f[a]))

    lo_side = np.arange(len(f)) if split_hz is None else np.flatnonzero(f < split_hz)
    hi_side = np.arange(len(f)) if split_hz is None else np.flatnonzero(f >= split_hz)
    left = right = None
    above = lo_side[u[lo_side] >= threshold]
    if above.size and above[0] != lo_side[0]:
        left = interp(above[0] - 1, above[0])
    above = hi_side[u[hi_side] >= threshold]
    if above.size and above[-1] != hi_side[-1]:
        right = interp(above[-1], above[-1] + 1)
    return left, right


# ---------------------------------------------------------------------------
# decimation
# ---------------------------------------------------------------------------

def decimation_fmax(f_lo: float, f_hi: float, fs_in: float, oversample: float = 2.0,
                    step: float = 0.25, m_max: float = 63.75) -> float:
    """The paper's rule: M = floor_step(fs_in / (2 * oversample * f_max)),
    f_max = max(|f_lo|, |f_hi|) (complex baseband, no re-centring), rounded
    down to the AFE's decimation grid (AFE58JD48: 1..63 in steps of 0.25)."""
    f_max = max(abs(f_lo), abs(f_hi))
    if not np.isfinite(f_max) or f_max <= 0:
        return 1.0
    m = np.floor(fs_in / (2.0 * oversample * f_max) / step) * step
    return float(min(max(m, 1.0), m_max))


def max_decimation(bandwidth_hz: float, fs: float) -> int:
    """Largest integer decimation that still satisfies Nyquist.

    Complex (IQ) baseband, so the criterion is ``fs_new >= B``; the band is
    assumed re-centrable. Always rounds down -- rounding up aliases.
    """
    if not np.isfinite(bandwidth_hz) or bandwidth_hz <= 0:
        return 1
    return max(1, int(np.floor(fs / bandwidth_hz)))


# ---------------------------------------------------------------------------
# the cycle
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Scene:
    """What the cycle is measured against: the truth, and the APU's prior.

    Built from measured data by ``picmus.Reference.scene()``. The truth is the
    line-averaged spectrum of the samples the cycle consumes; see
    ``picmus.reference``.

    The APU's prior is derived from the truth plus configured errors: the
    centre (``ApuConfig.centre_offset_hz``) and the initial edge guess for
    frame 2 (``prior_err_left_hz`` / ``prior_err_right_hz``). Nothing else of
    the truth reaches the APU; the frame-1 cluster span is a heuristic
    (``peak_half_span_hz``), not a property of the signal.
    """

    fs: float                 # baseband sample rate [Hz]
    f_lo_true: float          # -30 dB edges of the reference spectrum [Hz]
    f_hi_true: float
    centre_true: float        # centre of the reference band [Hz]
    peak_units_true: float | None = None
    # the true peak level in log units, if the source knows it (the synthetic
    # model does). None: use the peak of the m_win-averaged PEAK spectrum of
    # the same windows, a per-cycle relative reference (see sweep.py).

    @property
    def bw_true(self) -> float:
        return self.f_hi_true - self.f_lo_true


class BinSource(Protocol):
    """Anything that can measure a set of bin frequencies in (frame, window).

    ``frame`` is 0, 1, 2 for PEAK, EDGE coarse, EDGE fine; ``window`` counts
    the windows inside that frame.

    Must be deterministic in (window, frequency) so that every configuration
    run against the same source sees the same realisation (common random
    numbers).
    """

    def measure(self, freq_hz: np.ndarray, frame: int,
                window: int) -> BinMeasurement | WindowResult: ...


def _averaged(data: np.ndarray, m_ch: int, w: int) -> np.ndarray:
    """Coherent average of the first m_ch elements for window w."""
    return data[:m_ch, w].mean(axis=0)


class FpgaSource:
    """Pre-drawn time-domain windows through the bit-exact FPGA pipeline.

    ``data`` has shape (channels, windows, samples), the windows of the three
    frames concatenated: ``frame_sizes`` = (m_win, m_win_edge, m_win_edge).
    The window is the coherent average of the first ``m_ch`` channels, run
    through ``process_window``.

    NOTE: ``picmus.draw_cycle_data`` does not yet build data in the
    frame/window structure above ("frames" mode puts every window on a new
    transmit, "depth" mode puts all of them on one line). See CLAUDE.md.
    """

    def __init__(self, data: np.ndarray, fs: float, m_ch: int = 1,
                 hw: HardwareConfig = HardwareConfig(agc_peak=None),
                 frame_sizes: Sequence[int] | None = None):
        self.data, self.fs, self.m_ch, self.hw = data, fs, m_ch, hw
        self.offsets = np.concatenate([[0], np.cumsum(frame_sizes)]) \
            if frame_sizes is not None else None

    def measure(self, freq_hz: np.ndarray, frame: int, window: int) -> WindowResult:
        w = window if self.offsets is None else int(self.offsets[frame]) + window
        return process_window(_averaged(self.data, self.m_ch, w), freq_hz, self.fs, self.hw)


class HwSource:
    """Any source with ``iq(frame, window)`` (``PicmusSystemSource``,
    ``tinyprobe.AModeSource``, ...) measured through the bit-exact FPGA
    pipeline (``fpga_model.process_window``: Q2.14 input at the constant
    ``hw.fixed_gain``, Q2.14 Hann, 16-bit phase, CORDIC as ideal Q2.14,
    Q8.28 accumulator with wrap, 18-bit clip, 3*floor(log2)). Counts input
    saturation and accumulator overflow so a run can report them."""

    def __init__(self, base, fs: float, hw: HardwareConfig = HardwareConfig(agc_peak=None)):
        if hw.agc_peak is not None:
            raise ValueError("per-window AGC breaks the cycle; use agc_peak=None")
        self.base, self.fs, self.hw = base, fs, hw
        self.windows = self.saturated = self.overflowed = 0

    def iq(self, frame: int, window: int) -> np.ndarray:
        return self.base.iq(frame, window)

    def measure(self, freq_hz: np.ndarray, frame: int, window: int) -> WindowResult:
        x = self.base.iq(frame, window)
        lim = (1 << (self.hw.IQ_WIDTH - 1 - self.hw.IQ_FRAC))       # Q2.14 full scale
        g = self.hw.fixed_gain
        self.windows += 1
        self.saturated += bool(np.any(np.abs(x.real * g) >= lim)
                               or np.any(np.abs(x.imag * g) >= lim))
        r = process_window(x, np.asarray(freq_hz, dtype=float), self.fs, self.hw)
        self.overflowed += r.overflowed
        return r


def run_cycle(
    source: BinSource | np.ndarray,
    scene: Scene,
    cfg: ApuConfig,
    *,
    hw: HardwareConfig = HardwareConfig(agc_peak=None),
    debug_trace: list | None = None,
) -> CycleResult:
    """One three-phase refinement cycle.

    ``debug_trace``: if a list is given, one dict per frame is appended with
    the full bin set and every window's values -- for plotting only, it is
    past the interface boundary and no estimator ever sees it.

    ``source`` measures the bins of window w (see ``BinSource``). A plain
    array of pre-drawn windows is wrapped in an ``FpgaSource`` with
    ``cfg.m_ch`` and ``hw``; for any other source, ``m_ch`` and ``hw`` play
    no part.

    The default ``hw`` disables the per-window AGC on purpose: the cycle
    measures the peak in one frame and applies the derived threshold in the
    next two, which only works if the gain is constant across them. See the
    note on ``HardwareConfig.agc_peak``.
    """
    if isinstance(source, np.ndarray):
        source = FpgaSource(source, scene.fs, cfg.m_ch, hw,
                            frame_sizes=(cfg.m_win, cfg.m_win_edge, cfg.m_win_edge))
    fs = scene.fs
    bw_true = scene.bw_true

    # the APU's prior: 0 Hz (the demodulation frequency) plus any injected
    # error. Nothing from the signal: the scene's truth is used for scoring only
    centre_est = 0.0 + cfg.centre_offset_hz

    # ---------------- PHASE 1: peak -------------------------------------
    bins = place_peak_bins(centre_est, cfg)
    # one frame, m_win windows, same bins
    peak_windows = [source.measure(bins, 0, k) for k in range(cfg.m_win)]
    # the realised frequencies: the APU knows them, it wrote the freq_steps
    bin_hz = np.asarray(peak_windows[0].bin_hz, dtype=float)
    centre_idx = int(np.argmin(np.abs(bin_hz - centre_est)))
    overflowed = any(r.overflowed for r in peak_windows)
    if cfg.peak_slice == "all":
        # every bin of every window crosses the interface; the APU averages
        # per bin over the windows, then takes the top k (average-then-max)
        reports = [full_report(r) for r in peak_windows]
    else:
        reports = [peak_report(r, cfg.n_peak,
                               centre=None if cfg.peak_slice == "argmax" else centre_idx)
                   for r in peak_windows]
    peak_phase1 = estimate_peak(reports, cfg)
    if debug_trace is not None:
        debug_trace.append(dict(
            frame=0, phase="PEAK", bin_hz=bin_hz,
            log_power=[np.asarray(r.log_power, dtype=float) for r in peak_windows],
            reported=[r.bin_idx for r in reports], peak_units=peak_phase1))
    truth_acc = np.mean([to_linear(r.log_power) for r in peak_windows], axis=0)
    peak_truth = (scene.peak_units_true if scene.peak_units_true is not None
                  else float(to_units(truth_acc.max())))

    # ---------------- PHASES 2-3: edges ---------------------------------
    # the initial edge guess: the nominal band around the centre, plus any
    # injected extra error. Frame 2's spine and brackets are placed from it;
    # frames 2-3 have to find the true edges from there.
    f_left = centre_est - 0.5 * cfg.bw_nominal_hz - cfg.prior_err_left_hz
    f_right = centre_est + 0.5 * cfg.bw_nominal_hz + cfg.prior_err_right_hz
    peak_meas: list[tuple[float, str]] = [(peak_phase1, "peak")]
    peak_units = peak_phase1
    threshold = int(round(peak_units)) - cfg.threshold_drop

    lefts: list[float] = []
    rights: list[float] = []
    for phase, delta_f in enumerate((cfg.delta_f_coarse, cfg.delta_f_fine)):
        spine = not (phase == 1 and cfg.fine_layout == "edges_only")
        # frame 3 may use longer windows: its powers are higher by a known
        # amount, so its threshold is too
        off = cfg.fine_offset_units if phase == 1 else 0
        prior = (f_left, f_right)
        bins = place_edge_bins(centre_est, f_left, f_right, delta_f, cfg, spine=spine)
        # a new frame (the bins changed), m_win_edge windows on the new bins
        windows = [source.measure(bins, phase + 1, k) for k in range(cfg.m_win_edge)]
        bin_hz = np.asarray(windows[0].bin_hz, dtype=float)
        overflowed |= any(r.overflowed for r in windows)

        if cfg.n_center > 0:
            guard_idx = int(np.argmin(np.abs(bin_hz - centre_est)))
            guard = [slice_report(r, guard_idx, min(cfg.n_center, cfg.n_peak), "PEAK")
                     for r in windows]
            peak_meas.append((estimate_peak(guard, replace(cfg, peak_slice="fixed")) - off,
                              "guard"))
            peak_units = combine_peak(peak_meas, cfg)
            threshold = int(round(peak_units)) - cfg.threshold_drop

        if cfg.edge_slice == "fixed":
            # The APU placed the brackets, so it knows where the crossing is
            # expected. Reporting those same bins every window lets it average
            # them before locating the crossing, instead of letting the FPGA
            # pick whichever bin dipped first.
            il = int(np.argmin(np.abs(bin_hz - f_left)))
            ir = int(np.argmin(np.abs(bin_hz - f_right)))
            win_l = [slice_report(r, il, cfg.n_edge) for r in windows]
            win_r = [slice_report(r, ir, cfg.n_edge) for r in windows]
            f_left = interpolate_edge(_average_reports(win_l), bin_hz, threshold + off, cfg)
            f_right = interpolate_edge(_average_reports(win_r), bin_hz, threshold + off, cfg)
            per_l = per_r = [None] * len(windows)
        elif cfg.edge_slice == "all":
            # every bin of every window crosses the interface (24 x 8 bit, as
            # frame 1); the APU averages per bin in the linear domain and finds
            # the outermost crossings of the average -- the full-FFT rule on
            # the bins it placed. Each side looks at its own half (split
            # midway between the current edge estimates).
            order = np.argsort(bin_hz)
            avg = np.mean([to_linear(r.log_power) for r in windows], axis=0)
            avg_u = np.asarray(to_units(avg), dtype=float)
            # frame 2's coarse bins span the band, so the plain outermost
            # crossings work (as in the paper's pseudocode). Frame 3 has an
            # empty gap between its clusters: there each side searches only
            # its own half, so a side without a crossing cannot interpolate
            # across the gap. (Before 2026-11-26 frame 2 split too, which fails
            # when the band is off-centre and the edge lies between 0 Hz and
            # the first coarse bin -- TinyProbe at -15 dB.)
            f_l, f_r = outer_crossings(bin_hz[order], avg_u[order], threshold + off,
                                       split_hz=0.5 * (f_left + f_right) if phase > 0 else None)
            win_l = win_r = [None] * len(windows)
            per_l = per_r = [None] * len(windows)
            if phase > 0:
                f_l = f_left if f_l is None else f_l
                f_r = f_right if f_r is None else f_r
            if f_l is None or f_r is None:
                return CycleResult(peak_units, threshold, lefts, rights, [], bw_true,
                                   1, True, peak_truth, failed=True,
                                   reason="no threshold crossing in the averaged frame",
                                   overflowed=overflowed)
            f_left, f_right = f_l, f_r
        else:
            # the RTL: in every window, scan outward from the strongest bin and
            # report the pair bracketing the threshold; combine in frequency
            # without a spine there is no peak region to scan from: anchor the
            # scans at the gap between the two clusters
            anchor = None
            if not spine:
                # the gap lies midway between the two groups (they are centred on
                # frame 2's edges); clamp so both scans start inside the bin set
                n_l = int(np.clip(np.sum(bin_hz < 0.5 * (f_left + f_right)),
                                  1, len(bin_hz) - 1))
                anchor = (n_l - 1, n_l)   # each scan stays inside its own group
            if cfg.edge_finder == "system":
                pairs = [edge_reports_system(r, threshold + off) for r in windows]
            else:
                pairs = [edge_reports(r, threshold + off, cfg.n_edge, anchor=anchor)
                         for r in windows]
            win_l = [p[0] for p in pairs]
            win_r = [p[1] for p in pairs]
            f_l, per_l = combine_crossings(win_l, bin_hz, threshold + off, cfg)
            f_r, per_r = combine_crossings(win_r, bin_hz, threshold + off, cfg)
            # no crossing on a side in the fine frame (the truth fell outside
            # its brackets): keep the coarse estimate rather than fail
            if phase > 0:
                f_l = f_left if f_l is None else f_l
                f_r = f_right if f_r is None else f_r
            if f_l is None or f_r is None:
                return CycleResult(peak_units, threshold, lefts, rights, [], bw_true,
                                   1, True, peak_truth, failed=True,
                                   reason="no threshold crossing in any window",
                                   overflowed=overflowed)
            f_left, f_right = f_l, f_r

        if debug_trace is not None:
            debug_trace.append(dict(
                prior=prior,
                frame=phase + 1, phase=("EDGE coarse", "EDGE fine")[phase],
                bin_hz=bin_hz,
                log_power=[np.asarray(r.log_power, dtype=float) for r in windows],
                reports=[(l, r) for l, r in zip(win_l, win_r)],     # per window
                crossings=[(l, r) for l, r in zip(per_l, per_r)],   # per window
                threshold=threshold + off, units_offset=off,
                averaged=(avg_u if cfg.edge_slice == "all" else None),
                nperseg=((cfg.nperseg_fine if phase == 1 else cfg.nperseg)
                         if cfg.nperseg_fine else None),
                f_left=f_left, f_right=f_right))
        lefts.append(f_left)
        rights.append(f_right)

    bws = [r - l for l, r in zip(lefts, rights)]
    bw_guarded = bws[-1] * (1.0 + cfg.guard_frac)
    d = max_decimation(bw_guarded, fs)
    aliased = bool(fs / d < bw_true)

    return CycleResult(
        peak_units=peak_units,
        abs_threshold=threshold,
        f_left=lefts,
        f_right=rights,
        bw=bws,
        bw_true=bw_true,
        decimation=d,
        aliased=aliased,
        peak_truth_units=peak_truth,
        overflowed=overflowed,
    )
