"""
Bit-exact model of the FPGA pipeline, and the FPGA -> APU interface.

Pipeline mirrored from the RTL (thesis/rtl/src, top.sv defaults)
------------------------------------------------------------------
1. ``i/q_sample_i``   Q2.14 signed 16-bit
2. ``window_coeff_i`` Q2.14 signed 16-bit (Hann, non-negative)
3. windowing          16x16 -> 32-bit product, Q4.28, then cut to STAGE1_WIDTH =
                      24 bits (Q4.20): ``(p + 128) >>> 8``, round half up.
                      Until 2026-11-26 the RTL wrote ``(p + (1'sb1 << 7)) >>> 8``;
                      ``1'sb1`` is a signed -1, so it added -128: floor(p/256 - 1/2),
                      one LSB below round-to-nearest (checked with iverilog).
                      ``stage1_rtl_rounding=True`` reproduces that old RTL (for
                      RTL results simulated before the fix); the effect is a
                      -2^-20 offset per sample, far below the 3 dB log step.
4. oscillator         16-bit phase accumulator; the realised bin frequency is
                      ``round(f/fs * 2^16) * fs / 2^16`` (477 Hz grid at 31.25 MHz).
                      The APU writes the negated step, so the RTL computes
                      cos + j sin of a decreasing phase = exp(-j 2 pi f n / fs).
                      The CORDIC sees the top 14 phase bits (``phase[15:2]``,
                      scaled radians) and returns cos/sin as Q2.14 signed 16-bit.
                      Sample n meets phase (n+1)*step: the accumulator is
                      advanced before its first use (matches the RTL simulation)
5. complex multiply   24x16 -> 40-bit, Q6.34 (one DSP48E2 per real product)
6. accumulate         ``A += prod >>> SHIFT`` with SHIFT = 34 - ACCUM_FRAC = 6,
                      arithmetic shift (floors toward -inf, as Verilog ``>>>``)
                      into a 36-bit Q8.28 accumulator; wraps on overflow
7. clip               top POWER_INPUT_WIDTH = 18 bits, ``A[35 -: 18]`` -> Q8.10
                      (an arithmetic shift right by 18)
8. log power          ``3 * floor(log2(I^2 + Q^2))`` of the clipped values, 0 when
                      the argument is 0, saturated at the 8-bit output width

Checked against the RTL simulation (``validate.check_rtl_match``, the
testbench vectors and results in thesis/rtl): the threshold max - 30 agrees in
99.6-100 % of windows and the reported bin powers in ~93-96 %; the rest differ
by one 3 dB step, which the ideal CORDIC model below leaves open.

Everything up to step 8 is integer arithmetic performed exactly; the only
approximation is that the CORDIC is modelled as an ideally rounded cos/sin
rather than with its own gain and angle residuals (an ideal cos/sin of the
14-bit phase, rounded to Q2.14).


The interface is a hard boundary
--------------------------------
The APU never sees the full 24-bin spectrum. It sees an ``FpgaReport``: a
contiguous slice of (bin index, log power) pairs, N of them, around the argmax
in PEAK mode or around each threshold crossing in EDGE mode. Every APU-side
estimator in the study must take only that object. It is very easy to let an
estimator peek at the whole spectrum by accident, and doing so silently
invalidates the result, so the slice is produced once, here, and the full
spectrum is only reachable through a field named ``debug_*``.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

import numpy as np
from scipy import signal as _sp_signal

__all__ = [
    "HardwareConfig",
    "WindowResult",
    "BinMeasurement",
    "FpgaReport",
    "bin_frequencies",
    "process_window",
    "process_samples",
    "peak_report",
    "edge_reports",
]


@dataclass(frozen=True)
class HardwareConfig:
    """Widths and fractional bits, matching the RTL parameters."""

    IQ_WIDTH: int = 16
    IQ_FRAC: int = 14
    WIN_WIDTH: int = 16
    WIN_FRAC: int = 14
    STAGE1_WIDTH: int = 24        # windowed sample after the cut (Q4.20)
    OSC_WIDTH: int = 16
    OSC_FRAC: int = 14
    PHASE_WIDTH: int = 16
    CORDIC_PHASE_BITS: int = 14   # phase bits the CORDIC sees (phase[15:2])
    ACCUM_WIDTH: int = 36
    ACCUM_FRAC: int = 28
    POWER_INPUT_WIDTH: int = 18   # accumulator bits kept for the log stage
    POWER_WIDTH: int = 8          # log power output width
    POWER_SCALE: int = 3          # db_power = POWER_SCALE * floor(log2(.))
    stage1_rtl_rounding: bool = False  # True: -half LSB, as the RTL before the 2026-11-26 fix; False: +half

    agc_peak: float | None = 1.5  # per-window scaling to use the Q2.14 range
    fixed_gain: float = 0.5       # constant gain used when agc_peak is None
    window_sym: bool = False      # False = periodic Hann (spectral-analysis default)

    # NOTE on agc_peak: normalising every window to a fixed peak is what the
    # existing reference model does, and it is harmless as long as the
    # threshold is derived from the *same* window -- a uniform offset on all
    # bins cancels in (max - 30). It is NOT harmless once the peak is measured
    # in one frame and applied in another, as the three-phase cycle does: each
    # window would carry its own unknown offset and the transferred threshold
    # would be meaningless. The deployed system has a fixed AFE/TGC gain, so
    # use agc_peak=None (constant fixed_gain) for anything that carries a level
    # across phases. fixed_gain is chosen to keep ~5 sigma of headroom below
    # the Q2.14 saturation point for a unit-power complex signal.

    @property
    def stage1_shift(self) -> int:
        """Bits dropped from the 32-bit windowed product (8)."""
        return self.IQ_WIDTH + self.WIN_WIDTH - self.STAGE1_WIDTH

    @property
    def accum_shift(self) -> int:
        """PROD_FRAC - ACCUM_FRAC of the RTL (6)."""
        return self.IQ_FRAC + self.WIN_FRAC - self.stage1_shift + self.OSC_FRAC - self.ACCUM_FRAC

    @property
    def clip_shift(self) -> int:
        return self.ACCUM_WIDTH - self.POWER_INPUT_WIDTH

    @property
    def power_max(self) -> int:
        return (1 << self.POWER_WIDTH) - 1


def _quantize(x: np.ndarray, width: int, frac: int) -> np.ndarray:
    """Round-to-nearest and saturate into a signed fixed-point grid."""
    lo, hi = -(1 << (width - 1)), (1 << (width - 1)) - 1
    return np.clip(np.rint(np.asarray(x, dtype=float) * (1 << frac)), lo, hi).astype(np.int64)


def bin_frequencies(freq_hz, fs: float, cfg: HardwareConfig) -> np.ndarray:
    """Bin frequencies actually realised by the phase accumulator [Hz].

    The APU writes integer ``freq_steps``, so the requested frequency is
    quantised. The APU knows these values (it computed the steps), so using
    them downstream is legitimate.
    """
    return _step_hz(_freq_steps(freq_hz, fs, cfg), fs, cfg)


def _step_hz(steps, fs: float, cfg: HardwareConfig) -> np.ndarray:
    pw = 1 << cfg.PHASE_WIDTH
    steps = np.asarray(steps, dtype=np.int64) % pw
    return np.where(steps >= pw // 2, steps - pw, steps).astype(float) * fs / pw


def _freq_steps(freq_hz, fs: float, cfg: HardwareConfig) -> np.ndarray:
    pw = 1 << cfg.PHASE_WIDTH
    return np.rint(np.asarray(freq_hz, dtype=float) / fs * pw).astype(np.int64) % pw


@lru_cache(maxsize=64)
def _oscillator(steps: tuple[int, ...], n: int, osc_width: int, osc_frac: int,
                phase_width: int, cordic_bits: int) -> tuple[np.ndarray, np.ndarray]:
    """Quantised CORDIC output W[k, n] = exp(-j*2*pi*f*n/fs), as the RTL forms
    it: phase accumulator advanced by the negated step, top ``cordic_bits`` of
    the phase into the CORDIC, cos + j sin out.

    Cached: the oscillator depends only on the bin placement and window length,
    never on the data, so a Monte Carlo over realisations computes it once.
    """
    pw = 1 << phase_width
    nn = np.arange(1, n + 1, dtype=np.int64)    # the accumulator advances before its first use
    neg = (-np.asarray(steps, dtype=np.int64)) % pw            # what the APU writes
    phase = (neg[:, None] * nn[None, :]) % pw
    drop = phase_width - cordic_bits
    angle = 2.0 * np.pi * (phase >> drop).astype(float) / (1 << cordic_bits)
    return (_quantize(np.cos(angle), osc_width, osc_frac),
            _quantize(np.sin(angle), osc_width, osc_frac))


@lru_cache(maxsize=16)
def _hann(n: int, sym: bool, width: int, frac: int) -> np.ndarray:
    return _quantize(_sp_signal.windows.hann(n, sym=sym), width, frac)


@dataclass(frozen=True)
class WindowResult:
    """Everything one window of the FPGA pipeline produces."""

    bin_hz: np.ndarray        # realised bin frequencies [Hz]
    accum_re: np.ndarray      # int64, Q8.28 (36-bit)
    accum_im: np.ndarray
    clip_re: np.ndarray       # 18-bit range, Q8.10
    clip_im: np.ndarray
    log_power: np.ndarray     # int, multiples of POWER_SCALE
    overflowed: bool          # accumulator exceeded the ACCUM_WIDTH signed range

    @property
    def debug_power_float(self) -> np.ndarray:
        """Un-quantised |A|^2 from the full-precision accumulators (debug only)."""
        re = self.accum_re.astype(float)
        im = self.accum_im.astype(float)
        return re * re + im * im


@dataclass(frozen=True)
class BinMeasurement:
    """What one window delivers at the bins, from any source.

    The report functions below read only ``log_power``, so they work on this
    and on ``WindowResult`` alike. ``WindowResult`` comes from the bit-exact
    pipeline (real data); this comes from the frequency-domain model
    (``synthetic_signal.SyntheticSource.measure``), which has no accumulators.
    """

    bin_hz: np.ndarray        # bin frequencies [Hz]
    log_power: np.ndarray     # log units; float if the source is not quantised
    overflowed: bool = False


def _v(x):
    """A log-power value as it crosses the interface: int if integral
    (the RTL's 8-bit output), float otherwise (un-quantised model)."""
    x = float(x)
    return int(x) if x.is_integer() else x


def _safe_sum(products: np.ndarray) -> np.ndarray:
    """Sum along the last axis without silent int64 wraparound.

    If the conservative bound ``N * max|term|`` fits in int64 the fast path is
    exact; otherwise fall back to Python's arbitrary-precision integers so an
    overflow in the *model* can never be mistaken for one in the hardware.
    """
    n = products.shape[-1]
    peak = int(np.abs(products).max(initial=0))
    if peak == 0 or n * peak < (1 << 62):
        return products.sum(axis=-1)
    return np.array(
        [sum(int(v) for v in row) for row in products.reshape(-1, n)],
        dtype=object,
    ).reshape(products.shape[:-1])


def process_window(
    iq: np.ndarray,
    freq_hz: np.ndarray,
    fs: float,
    cfg: HardwareConfig = HardwareConfig(),
) -> WindowResult:
    """Run one analysis window through the bit-exact pipeline."""
    iq = np.asarray(iq)
    n = iq.shape[-1]
    k = len(freq_hz)

    # -- per-window scaling into the Q2.14 range (the RTL sees whatever the
    #    AFE/TGC hands it; the reference model normalises, so make it optional)
    x = iq
    if cfg.agc_peak is not None:
        peak = float(np.max(np.abs(x))) if n else 0.0
        if peak > 0:
            x = x * (cfg.agc_peak / peak)
    else:
        x = x * cfg.fixed_gain

    i_q = _quantize(x.real, cfg.IQ_WIDTH, cfg.IQ_FRAC)
    q_q = _quantize(x.imag, cfg.IQ_WIDTH, cfg.IQ_FRAC)

    w_q = _hann(n, cfg.window_sym, cfg.WIN_WIDTH, cfg.WIN_FRAC)
    return process_samples(i_q, q_q, w_q, _freq_steps(freq_hz, fs, cfg), fs, cfg)


def process_samples(i_q: np.ndarray, q_q: np.ndarray, w_q: np.ndarray, steps: np.ndarray,
                    fs: float, cfg: HardwareConfig = HardwareConfig()) -> WindowResult:
    """The pipeline from the RTL's input ports on: Q2.14 integer samples and
    window coefficients, and the (positive) phase steps ``round(f/fs * 2^PW)``;
    the RTL is fed their negation. ``process_window`` calls this after scaling
    and quantising; ``validate`` feeds it the RTL testbench vectors directly."""
    i_q, q_q, w_q = (np.asarray(v, dtype=np.int64) for v in (i_q, q_q, w_q))
    steps = np.asarray(steps, dtype=np.int64) % (1 << cfg.PHASE_WIDTH)
    n = len(i_q)
    k = len(steps)

    # -- stage 1: windowing, 16x16 -> 32 bit, cut to STAGE1_WIDTH (see step 3)
    t = cfg.stage1_shift
    off = (-(1 << (t - 1)) if cfg.stage1_rtl_rounding else (1 << (t - 1))) if t > 0 else 0
    xw_re = (i_q * w_q + off) >> t
    xw_im = (q_q * w_q + off) >> t

    # -- oscillator: W[n] = exp(-j*2*pi*phase[n]/2^PW)
    w_re, w_im = _oscillator(tuple(int(s) for s in steps), n,
                             cfg.OSC_WIDTH, cfg.OSC_FRAC, cfg.PHASE_WIDTH,
                             cfg.CORDIC_PHASE_BITS)

    # -- stage 2: complex multiply, then arithmetic shift into the accumulator
    prod_re = xw_re[None, :] * w_re - xw_im[None, :] * w_im
    prod_im = xw_re[None, :] * w_im + xw_im[None, :] * w_re

    sh = cfg.accum_shift
    if sh > 0:
        prod_re = prod_re >> sh      # Python/numpy >> on signed ints floors,
        prod_im = prod_im >> sh      # matching Verilog's arithmetic >>>
    elif sh < 0:
        prod_re = prod_re << (-sh)
        prod_im = prod_im << (-sh)

    acc_re = _safe_sum(prod_re)
    acc_im = _safe_sum(prod_im)

    limit = 1 << (cfg.ACCUM_WIDTH - 1)
    overflowed = bool(
        np.any(np.abs(np.asarray(acc_re, dtype=object)) >= limit)
        or np.any(np.abs(np.asarray(acc_im, dtype=object)) >= limit)
    )
    # an overflowing accumulator wraps in two's complement, as the RTL does
    def _wrap(v) -> int:
        return ((int(v) + limit) % (2 * limit)) - limit

    acc_re = np.asarray([_wrap(v) for v in np.ravel(acc_re)], dtype=np.int64).reshape(k)
    acc_im = np.asarray([_wrap(v) for v in np.ravel(acc_im)], dtype=np.int64).reshape(k)

    # -- stage 3: keep the top POWER_INPUT_WIDTH bits, A[ACCUM_WIDTH-1 -: 18]
    clip_re = acc_re >> cfg.clip_shift
    clip_im = acc_im >> cfg.clip_shift

    # -- stage 4: 3 * floor(log2(I^2 + Q^2))
    mag_sq = clip_re.astype(object) ** 2 + clip_im.astype(object) ** 2
    log_power = np.empty(k, dtype=np.int64)
    for j, m in enumerate(mag_sq):
        m = int(m)
        log_power[j] = 0 if m == 0 else min(cfg.POWER_SCALE * (m.bit_length() - 1),
                                            cfg.power_max)

    return WindowResult(
        bin_hz=_step_hz(steps, fs, cfg),
        accum_re=acc_re,
        accum_im=acc_im,
        clip_re=clip_re,
        clip_im=clip_im,
        log_power=log_power,
        overflowed=overflowed,
    )


# ---------------------------------------------------------------------------
# FPGA -> APU interface
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FpgaReport:
    """The only thing that crosses the interface.

    ``bin_idx`` and ``log_pwr`` are a contiguous slice of the bin array. The
    APU knows the frequency of every index because it wrote the freq_steps, so
    indices are enough; no frequencies are transmitted.
    """

    mode: Literal["PEAK", "EDGE"]
    bin_idx: tuple[int, ...]
    log_pwr: tuple[int, ...]

    def __post_init__(self) -> None:
        if len(self.bin_idx) != len(self.log_pwr):
            raise ValueError("bin_idx and log_pwr must have equal length")

    @property
    def n(self) -> int:
        return len(self.bin_idx)


def _slice_around(centre: int, n_report: int, n_bins: int) -> tuple[int, ...]:
    """Contiguous slice of ``n_report`` indices centred on ``centre``.

    Clamped to the array, which is what a shift register that runs out of
    neighbours at the edge of the bin set would deliver.
    """
    half = n_report // 2
    start = max(0, min(centre - half, n_bins - n_report))
    return tuple(range(start, start + n_report))


def peak_report(result: WindowResult, n_report: int = 3,
                centre: int | None = None) -> FpgaReport:
    """PEAK mode: a contiguous slice of bins.

    ``centre=None`` tracks the argmax of this window (a streaming comparator;
    ties go to the lowest index, as a strictly-greater update would give).
    An explicit ``centre`` reports a *fixed* slice instead -- the bins the APU
    chose -- which is a counter, not a comparator, so it is if anything cheaper.

    Which one to use is not a free choice. On speckle the per-window argmax
    wanders by roughly the spectral correlation width (~1 MHz for a 5.2 MHz
    probe), so argmax-tracked slices from consecutive windows barely overlap
    and cannot be averaged bin-by-bin. Worse, averaging per-window maxima
    preserves the upward max bias in full. A fixed slice lets the APU average
    the *same* bins across windows and take the maximum afterwards, which is
    what actually removes the bias. ``experiments.peak_slice_comparison``
    measures the difference; it is about 2.5x in RMS error.
    """
    lp = result.log_power
    c = int(np.argmax(lp)) if centre is None else int(centre)
    idx = _slice_around(c, n_report, len(lp))
    return FpgaReport("PEAK", idx, tuple(_v(lp[i]) for i in idx))


def full_report(result: WindowResult) -> FpgaReport:
    """PEAK mode, every bin: the whole 24-value log-power vector of the window
    (24 x 8 bit = 192 bit). No selection logic on the FPGA; how the peak is
    found is then entirely the APU's choice."""
    lp = result.log_power
    return FpgaReport("PEAK", tuple(range(len(lp))), tuple(_v(v) for v in lp))


def slice_report(result: WindowResult, centre: int, n_report: int,
                 mode: Literal["PEAK", "EDGE"] = "EDGE") -> FpgaReport:
    """A fixed slice of bins at an index the APU chose.

    Hardware-wise this is a counter and a shift register: cheaper than the
    comparator-triggered slice of ``edge_reports``, and it lets the APU average
    the *same* bins across windows before locating the crossing itself.
    """
    lp = result.log_power
    idx = _slice_around(int(centre), n_report, len(lp))
    return FpgaReport(mode, idx, tuple(_v(lp[i]) for i in idx))


def edge_reports(
    result: WindowResult,
    abs_threshold: int,
    n_report: int = 2,
    anchor: tuple[int, int] | None = None,
) -> tuple[FpgaReport | None, FpgaReport | None]:
    """EDGE mode: slices around the left and right threshold crossings.

    Scans outward from the maximum bin on each side, as the RTL edge finders
    do, over **all** bins with no early exit: every crossing found overwrites
    the previous one, so the *outermost* crossing is reported. That is the
    same pair a scan from the outside inward would stop at first. Returns
    ``None`` for a side with no crossing (the signal never falls below the
    threshold inside the bin set).

    Why no early exit: stopping at the *first* crossing is an order
    statistic. A speckle dip inside the band stops the scan early, so the
    edge lands too far inward and the bandwidth too narrow (the aliasing
    direction): measured -13 % bias, 80-92 % aliasing on the synthetic model,
    and averaging over windows cannot remove a bias. The RTL scans all bins
    the same way.

    ``anchor`` = (left_start, right_start) replaces the argmax as the scan
    origin -- for bin layouts with no bins at the band centre (frame 3
    ``edges_only``), where the strongest bin can sit in either edge cluster.
    In hardware: a start-index register the APU writes, instead of the argmax.
    """
    lp = result.log_power
    n = len(lp)
    peak = int(np.argmax(lp))
    start_l, start_r = (peak, peak) if anchor is None else anchor

    # no early exit: keep scanning, the last (outermost) crossing wins
    left = None
    for i in range(start_l, 0, -1):
        if lp[i] >= abs_threshold > lp[i - 1]:
            idx = _slice_around(i - 1 + n_report // 2, n_report, n) if n_report > 2 \
                else (i - 1, i)
            left = FpgaReport("EDGE", tuple(idx), tuple(_v(lp[j]) for j in idx))

    right = None
    for i in range(start_r, n - 1):
        if lp[i] >= abs_threshold > lp[i + 1]:
            idx = _slice_around(i + 1 - n_report // 2, n_report, n) if n_report > 2 \
                else (i, i + 1)
            right = FpgaReport("EDGE", tuple(idx), tuple(_v(lp[j]) for j in idx))

    return left, right


def edge_reports_system(
    result,
    abs_threshold: float,
) -> tuple[FpgaReport | None, FpgaReport | None]:
    """The edge finders of the complete system model, verbatim in behaviour.

    ``find_left_edge_hw`` / ``find_right_edge_points`` (the reference for
    ``find_bw_left_edge_absolute.sv`` / ``find_bw_right_edge_absolute.sv``):
    bins sorted by frequency, the scan starts at the bin nearest 0 Hz (not the
    argmax), runs over every bin with no early exit, so the outermost crossing
    wins. Crossing conditions, exactly as in the model:

    * left : P[i-1] <= thr <  P[i]     (a bin equal to thr counts as *below*)
    * right: P[i+1] <  thr <= P[i]     (a bin equal to thr counts as *above*)

    The right scan starts one bin above the start bin, so the pair (start,
    start+1) is only ever examined by the left scan.
    """
    lp = np.asarray(result.log_power, dtype=float)
    f = np.asarray(result.bin_hz, dtype=float)
    if np.any(np.diff(f) < 0):
        raise ValueError("bins must be sorted by frequency")
    n = len(lp)
    start = int(np.argmin(np.abs(f)))
    left = right = None
    for i in range(start, 0, -1):
        if lp[i - 1] <= abs_threshold < lp[i]:
            left = FpgaReport("EDGE", (i - 1, i), (_v(lp[i - 1]), _v(lp[i])))
    for i in range(start + 1, n - 1):
        if lp[i + 1] < abs_threshold <= lp[i]:
            right = FpgaReport("EDGE", (i, i + 1), (_v(lp[i]), _v(lp[i + 1])))
    return left, right
