"""
Run the three-phase cycle (``apu.run_cycle``) on PICMUS data through the
complete system model -- the real-data counterpart of ``synth_cycle.py``.

Data: PICMUS RF through the thesis' virtual AFE (``picmus.load``: 125 MHz,
ideal BPF, IQ demodulation at 5.208 MHz, ideal LPF, decimate by 4 -> 31.25 MHz
complex baseband).

Frames and windows (the user's definition, see ``apu``):

* frame f (0 = PEAK, 1 = EDGE coarse, 2 = EDGE fine) is transmit angle
  ``a0 + f*stride`` -- a new acquisition, so the bins can be reprogrammed;
* window k of a frame is the k-th consecutive ``nperseg``-sample segment in
  depth, starting at ``depth_cm``, on the same bins. No TGC, so the level
  drops from window to window, as in the deployed system;
* every window is the coherent IQ average of ``m_ch`` adjacent elements
  starting at ``c0`` (what AVG_EN does for m_ch = 2).

One seed = one draw of (a0, c0); every configuration sees the same draw.

Bin powers follow the complete system model (``sparse_dft`` +
``hw_log_power``): a streaming sparse DFT with a periodic Hann window, the
accumulator quantised to Q.56 integers, |A|^2 in integer arithmetic,
3*floor(log2(.)). No accumulator clipping and no 8-bit output limit, as in
that model. The edge finders of that model are ``apu.ApuConfig(edge_finder=
"system")``, the default here.

Truth is **per cycle** (``cycle_truth``): the mean |A(f)|^2 (dense 4096-point
FFT, same Hann, same scale, same channel averaging) of exactly the windows
that cycle measured -- m_win in frame 1, m_win_edge in each of frames 2 and 3
-- and its outermost -30 dB crossings. That is the bandwidth an ideal
estimator could get from the same samples, so the error and the aliasing
rate measure the estimator, not line-to-line variation of the data.

The ensemble average over every angle x adjacent-element group x window depth
(``system_reference``) still sets the constant gain and the APU's nominal
prior (centre, initial edge guess); it is no longer what the cycle is scored
against.

Run::

    python -m bw_sim.picmus_cycle --dataset carotid_long            # summary vs FFT
    python -m bw_sim.picmus_cycle --dataset carotid_long --compare  # + RTL rule
    python -m bw_sim.picmus_cycle --plot --dataset carotid_long --seed 3
"""

from __future__ import annotations

import argparse
import copy
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Sequence

import numpy as np
from scipy import signal

from . import picmus
from .apu import ApuConfig, Scene, run_cycle
from .fft_baseline import add_fft_columns, compare, fft_estimate
from .fpga_model import BinMeasurement
from .sweep import _show, cycle_row, summarise
from .synth_cycle import QUANT_CENTRE_UNITS, PlotView, figure_legend, plot_cycle_view

__all__ = ["sparse_dft", "hw_log_power", "SystemReference", "system_reference",
           "PicmusSystemSource", "run_picmus", "plot_picmus_cycle"]

ACCUM_FRAC = 56
MHZ = 1e6


# ---------------------------------------------------------------------------
# the complete system model
# ---------------------------------------------------------------------------

def sparse_dft(x: np.ndarray, freqs: np.ndarray, fs: float) -> np.ndarray:
    """``streaming_dft_processor``: sum_n x[n] h[n] exp(-j 2 pi f n / fs).

    Periodic Hann (``scipy.signal.windows.get_window('hann', N)``). The
    streaming recursion W *= E and this direct sum agree to float rounding.
    """
    n = len(x)
    win = signal.windows.get_window("hann", n)
    e = np.exp(-2j * np.pi * np.outer(np.asarray(freqs, dtype=float), np.arange(n)) / fs)
    return e @ (np.asarray(x) * win)


def hw_log_power(a: np.ndarray, accum_frac: int = ACCUM_FRAC) -> np.ndarray:
    """``calculate_hw_log_power``: 3*floor(log2(I^2+Q^2)) of the Q.accum_frac
    integers (truncated towards zero), in exact integer arithmetic."""
    scale = 2.0 ** accum_frac
    out = []
    for v in np.atleast_1d(a):
        i, q = int(v.real * scale), int(v.imag * scale)
        m = i * i + q * q
        out.append(0 if m <= 0 else 3 * (m.bit_length() - 1))
    return np.asarray(out, dtype=float)


# ---------------------------------------------------------------------------
# truth
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SystemReference:
    dataset: str
    start: int                 # first sample of window 0
    nperseg: int
    n_windows: int             # window depths covered
    m_ch: int
    scale: float               # constant gain applied to the IQ data
    f_hz: np.ndarray           # dense grid
    mean_pow: np.ndarray       # mean |A|^2 on f_hz (float scale)
    f_lo: float
    f_hi: float
    centre: float              # midpoint of the -6 dB band
    level_units: float         # peak of mean_pow in the system's log units
    fs: float
    n_lines: int
    snr_db: float              # mean power over the deepest samples' power

    @property
    def bw(self) -> float:
        return self.f_hi - self.f_lo

    def scene(self) -> Scene:
        return Scene(fs=self.fs, f_lo_true=self.f_lo, f_hi_true=self.f_hi,
                     centre_true=self.centre, peak_units_true=self.level_units)


def _groups(x: np.ndarray, m_ch: int) -> np.ndarray:
    """Coherent mean of every m_ch adjacent elements: axis 1 shrinks to E-m_ch+1."""
    n = x.shape[1] - m_ch + 1
    return sum(x[:, j:j + n] for j in range(m_ch)) / m_ch


@lru_cache(maxsize=8)
def system_reference(dataset: str, depth_cm: float, nperseg: int, n_windows: int,
                     m_ch: int, nfft: int = 4096) -> SystemReference:
    data = picmus.load(dataset)
    s0 = data.sample_at(depth_cm)
    if s0 < 0 or s0 + n_windows * nperseg > data.n_samples:
        raise ValueError("cycle windows fall outside the recorded depth")
    seg = np.asarray(data.iq[:, :, s0:s0 + n_windows * nperseg]).astype(np.complex128)
    scale = 1.0 / float(np.sqrt(np.mean(np.abs(seg) ** 2)))   # one constant gain
    win = signal.windows.get_window("hann", nperseg)
    acc = np.zeros(nfft)
    n_lines = 0
    for a in range(data.n_angles):
        g = _groups(seg[a:a + 1], m_ch)[0] * scale               # (groups, samples)
        w = g.reshape(g.shape[0], n_windows, nperseg) * win
        acc += (np.abs(np.fft.fft(w, nfft, axis=-1)) ** 2).sum(axis=(0, 1))
        n_lines += g.shape[0] * n_windows
    mean_pow = np.fft.fftshift(acc / n_lines)
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / data.fs))
    db = 10.0 * np.log10(mean_pow / mean_pow.max())
    f_lo, f_hi = picmus._outer_crossings(f, db, 30.0)
    f_lo6, f_hi6 = picmus._outer_crossings(f, db, 6.0)
    deep = np.asarray(data.iq[:, :, -512:]).astype(np.complex128) * scale
    snr = 10.0 * np.log10(1.0 / np.mean(np.abs(deep) ** 2))
    level = 3.0 * np.log2(mean_pow.max() * 2.0 ** (2 * ACCUM_FRAC))
    return SystemReference(dataset=dataset, start=s0, nperseg=nperseg,
                           n_windows=n_windows, m_ch=m_ch, scale=scale, f_hz=f,
                           mean_pow=mean_pow, f_lo=f_lo, f_hi=f_hi,
                           centre=0.5 * (f_lo6 + f_hi6), level_units=level,
                           fs=data.fs, n_lines=n_lines, snr_db=float(snr))


@dataclass(frozen=True)
class CycleTruth:
    """The full-spectrum answer for one cycle: the windows it measured."""

    f_hz: np.ndarray
    mean_pow: np.ndarray       # mean |A|^2 of the cycle's windows (float scale)
    f_lo: float
    f_hi: float
    level_units: float         # its peak in the system's log units
    n_windows: int

    @property
    def bw(self) -> float:
        return self.f_hi - self.f_lo


def cycle_truth(src: "PicmusSystemSource", cfg: ApuConfig, nfft: int = 4096,
                drop_db: float = 30.0) -> CycleTruth:
    """Per-cycle truth: dense mean |A(f)|^2 over every window ``run_cycle``
    measures with ``cfg`` (frame 0: m_win, frames 1-2: m_win_edge each)."""
    ref = src.ref
    used = ([(0, k) for k in range(cfg.m_win)]
            + [(fr, k) for fr in (1, 2) for k in range(cfg.m_win_edge)])
    # each window's periodogram scaled to the frame-1 window length (sum w^2),
    # so windows of different length (nperseg_fine) average as one PSD
    p = np.zeros(nfft)
    for fr, k in used:
        x = src.iq(fr, k)
        win = signal.windows.get_window("hann", len(x))
        p += np.abs(np.fft.fft(x * win, nfft)) ** 2 * src.power_scale(len(x))
    p = np.fft.fftshift(p / len(used))
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / ref.fs))
    f_lo, f_hi = picmus._outer_crossings(f, 10.0 * np.log10(p / p.max()), drop_db)
    return CycleTruth(f_hz=f, mean_pow=p, f_lo=f_lo, f_hi=f_hi,
                      level_units=3.0 * np.log2(p.max() * 2.0 ** (2 * ACCUM_FRAC)),
                      n_windows=len(used))


def truth_bw_at(truth: CycleTruth, level_units: float) -> float | None:
    """BW of the cycle truth at an absolute level in FPGA units."""
    try:
        lo, hi = picmus._outer_crossings(
            truth.f_hz, 3.0 * np.log2(np.maximum(truth.mean_pow, 1e-300)
                                      * 2.0 ** (2 * ACCUM_FRAC)) - level_units, 0.0)
    except ValueError:
        return None
    return hi - lo


def split_row(res, truth: CycleTruth, cfg: ApuConfig) -> dict:
    """The error split: threshold error [units] = estimated threshold (floor-
    centred) - (true max - drop); edge error [%] = final BW vs the truth's
    BW at that same threshold, i.e. the refinement alone."""
    if res.failed:
        return {}
    thr = res.abs_threshold + QUANT_CENTRE_UNITS
    own = truth_bw_at(truth, thr)
    return dict(thr_err_u=thr - (truth.level_units - cfg.threshold_drop),
                edge_err_pct=np.nan if own is None else 100.0 * (res.bw[-1] - own) / own)


def score(res, truth: CycleTruth, fs: float):
    """``res`` re-scored against the per-cycle truth (BW, aliasing, peak)."""
    out = replace(res, bw_true=truth.bw, peak_truth_units=truth.level_units)
    if not res.failed:
        out.aliased = bool(fs / res.decimation < truth.bw)
    return out


# ---------------------------------------------------------------------------
# the bin source
# ---------------------------------------------------------------------------

class PicmusSystemSource:
    """``apu.BinSource`` on PICMUS data through the complete system model."""

    def __init__(self, ref: SystemReference, seed: int, angle_stride: int = 1,
                 n_frames: int = 3, nperseg_fine: int | None = None,
                 a0: int | None = None, c0: int | None = None):
        self.ref = ref
        self.data = picmus.load(ref.dataset)
        self.stride = angle_stride
        self.nperseg_fine = nperseg_fine
        rng = np.random.default_rng(seed)
        need = (n_frames - 1) * angle_stride + 1
        self.a0 = int(rng.integers(0, self.data.n_angles - need + 1))
        self.c0 = int(rng.integers(0, self.data.n_elements - ref.m_ch + 1))
        # explicit start transmit / element (sequence plots) override the draw
        if a0 is not None:
            if not 0 <= a0 <= self.data.n_angles - need:
                raise ValueError(f"start transmit {a0} out of range 0..{self.data.n_angles - need}")
            self.a0 = int(a0)
        if c0 is not None:
            self.c0 = int(c0)

    def with_fine(self, nperseg_fine: int | None) -> "PicmusSystemSource":
        """The same draw (angle, elements) with another frame-3 window length."""
        out = copy.copy(self)
        out.nperseg_fine = nperseg_fine
        return out

    def nperseg(self, frame: int) -> int:
        """Window length of a frame: frame 3 (index 2) may be longer."""
        return self.nperseg_fine if (frame == 2 and self.nperseg_fine) else self.ref.nperseg

    def power_scale(self, n: int) -> float:
        """Factor taking |A|^2 of an n-sample Hann window to the frame-1 scale."""
        w0 = signal.windows.get_window("hann", self.ref.nperseg)
        w = signal.windows.get_window("hann", n)
        return float(np.sum(w0 ** 2) / np.sum(w ** 2))

    def iq(self, frame: int, window: int) -> np.ndarray:
        """The channel-averaged, scaled IQ samples of (frame, window): window k
        is the k-th consecutive segment of the frame's length from the start
        depth."""
        r = self.ref
        n = self.nperseg(frame)
        s = r.start + window * n
        if s + n > self.data.n_samples:
            raise ValueError(f"frame {frame} window {window} ({n} samples) runs "
                             "past the recorded depth")
        x = np.asarray(self.data.iq[self.a0 + frame * self.stride,
                                    self.c0:self.c0 + r.m_ch, s:s + n])
        return x.astype(np.complex128).mean(axis=0) * r.scale

    def measure(self, freq_hz, frame: int, window: int) -> BinMeasurement:
        f = np.asarray(freq_hz, dtype=float)
        a = sparse_dft(self.iq(frame, window), f, self.ref.fs)
        return BinMeasurement(bin_hz=f, log_power=hw_log_power(a))

    def dense_power(self, f: np.ndarray, frame: int, window: int) -> np.ndarray:
        """|A(f)|^2 of (frame, window) on a dense grid, on the frame-1 scale
        (a longer frame-3 window is divided by its sum(w^2) ratio; plots only)."""
        x = self.iq(frame, window)
        return np.abs(sparse_dft(x, f, self.ref.fs)) ** 2 * self.power_scale(len(x))


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------

def _reference_for(cfgs: Sequence[ApuConfig], dataset: str, depth_cm: float,
                   nperseg: int) -> SystemReference:
    m_ch = {c.m_ch for c in cfgs}
    if len(m_ch) != 1:
        raise ValueError("one m_ch per run (it changes the truth)")
    n_win = max(max(c.m_win, c.m_win_edge) for c in cfgs)
    return system_reference(dataset, depth_cm, nperseg, n_win, m_ch.pop())


def _check_lengths(cfg: ApuConfig, ref: SystemReference) -> None:
    if cfg.nperseg != ref.nperseg:
        raise ValueError(f"cfg.nperseg {cfg.nperseg} != reference {ref.nperseg}")


def run_picmus(configs: Sequence[ApuConfig], *, dataset: str = "contrast_speckle",
               depth_cm: float = 2.5, nperseg: int = 256, angle_stride: int = 1,
               n_seeds: int = 300, seed0: int = 0) -> tuple[list[dict], SystemReference]:
    """Every configuration against the same ``n_seeds`` draws of (angle, element),
    each cycle scored against its own truth (``cycle_truth``)."""
    ref = _reference_for(configs, dataset, depth_cm, nperseg)
    scene = ref.scene()
    rows: list[dict] = []
    for s in range(n_seeds):
        base = PicmusSystemSource(ref, seed0 + s, angle_stride)
        truths: dict[tuple, CycleTruth] = {}
        ffts: dict[tuple, object] = {}
        for ci, cfg in enumerate(configs):
            _check_lengths(cfg, ref)
            src = base.with_fine(cfg.nperseg_fine)
            key = (cfg.m_win, cfg.m_win_edge, cfg.nperseg_fine)
            if key not in truths:
                truths[key] = cycle_truth(src, cfg)
            fkey = key + (cfg.peak_estimator, cfg.peak_k, cfg.threshold_drop,
                          cfg.guard_frac)
            if fkey not in ffts:
                ffts[fkey] = (fft_estimate(src, cfg, scene.fs),
                              fft_estimate(src, cfg, scene.fs, matched=True))
            res = score(run_cycle(src, scene, cfg), truths[key], scene.fs)
            row = cycle_row(ci, s, cfg, res, scene.fs)
            row["bw_true_global"] = ref.bw
            row.update(split_row(res, truths[key], cfg))
            row.update(compare(res, ffts[fkey][0], scene.fs, bw_true=truths[key].bw))
            row.update(compare(res, ffts[fkey][1], scene.fs, bw_true=truths[key].bw,
                               suffix="_m"))
            rows.append(row)
    return rows, ref


def plot_picmus_cycle(cfg: ApuConfig, seed: int = 0, *, dataset: str = "contrast_speckle",
                      depth_cm: float = 0.5, nperseg: int = 256, angle_stride: int = 1,
                      compact: bool = False, a0: int | None = None, c0: int | None = None,
                      container=None, legend: bool = True, title: str | None = None,
                      style: dict | None = None, span_hz: float | None = None):
    """One cycle, frame by frame -- the same figure as ``synth_cycle --plot``.
    ``span_hz``: fixed x range +/-span around 0 Hz (default: around the band).


    Dense curves: the window's |A(f)|^2 through the same Hann/DFT (what the
    sparse bins sample, before quantisation); the averaged panels show the
    mean over that frame's windows. The cycle's own truth (mean over every
    window it measured) is not drawn; red dashed: its edges at max - 30;
    orange dashed (edge frames): its edges at the APU's own threshold. FPGA
    values are drawn +1.5 u (floor centring). Normalised to the truth's peak.
    """
    ref = _reference_for([cfg], dataset, depth_cm, nperseg)
    scene = ref.scene()
    _check_lengths(cfg, ref)
    src = PicmusSystemSource(ref, seed, angle_stride, nperseg_fine=cfg.nperseg_fine,
                             a0=a0, c0=c0)
    trace: list[dict] = []
    truth = cycle_truth(src, cfg)
    res = score(run_cycle(src, scene, cfg, debug_trace=trace), truth, scene.fs)
    lo, hi = truth.f_lo, truth.f_hi
    span = 1.6 * max(ref.f_hi - ref.centre, ref.centre - ref.f_lo, hi - ref.centre,
                     ref.centre - lo)
    f = np.linspace(ref.centre - span, ref.centre + span, 1500)
    if span_hz is not None:
        f = np.linspace(-span_hz, span_hz, 1500)
    peak = truth.mean_pow.max()
    view = PlotView(
        f=f, expected=np.interp(f, truth.f_hz, truth.mean_pow) / peak,
        dense=lambda fr, w: src.dense_power(f, fr, w) / peak,
        level_units=truth.level_units, edges=(lo, hi), y_floor=-60.0,
        title=(f"PICMUS {dataset} @ {depth_cm:g} cm (+{ref.n_windows}x{nperseg} samples), "
               f"angle {src.a0}+, elements {src.c0}..{src.c0 + ref.m_ch - 1}, "
               f"system model"
               + (f", frame 3 N={cfg.nperseg_fine}" if cfg.nperseg_fine else "")),
        fs=ref.fs,
        quant_offset=QUANT_CENTRE_UNITS)
    fig = plot_cycle_view(view, cfg, res, trace, seed, compact=compact,
                          container=container, legend=legend, title=title, style=style)
    return fig, res, ref, truth, src


def plot_picmus_sequence(cfg: ApuConfig, *, dataset: str = "carotid_long",
                         starts: Sequence[int] = (0, 9, 72), depths: Sequence[float] = (0.5,),
                         c0: int = 63, nperseg: int = 256, angle_stride: int = 1):
    """Independent cycles stacked, one compact row each: does the estimate
    follow the spectrum as it changes?

    Rows are every (start transmit, depth) pair: a cycle started at transmit
    ``a0`` uses transmits a0, a0+stride, a0+2*stride for its three frames.
    The element pair ``c0`` is fixed (one receive channel watched over time).
    Each row is normalised to its own cycle's spectrum peak.
    """
    import matplotlib.pyplot as plt
    rows = [(a, d) for d in depths for a in starts]
    fig = plt.figure(figsize=(14.5, 4.4 * len(rows) + 0.6), layout="constrained")
    subs = np.atleast_1d(fig.subfigures(len(rows), 1))
    out = []
    for sub, (a, d) in zip(subs, rows):
        _, res, ref, truth, src = plot_picmus_cycle(
            cfg, 0, dataset=dataset, depth_cm=d, nperseg=nperseg,
            angle_stride=angle_stride, compact=True, a0=a, c0=c0, container=sub,
            legend=False, title="")
        ang = np.degrees(src.data.angles[a])
        bw = res.bw[-1] if not res.failed else float("nan")
        sub.suptitle(f"cycle on transmits {a + 1}, {a + 1 + angle_stride}, "
                     f"{a + 1 + 2 * angle_stride} (angle {ang:+.1f} deg), depth {d:g} cm: "
                     f"estimated BW {bw / MHZ:.3f} MHz -> D = {res.decimation}",
                     fontsize=11)
        out.append((a, d, res))
    figure_legend(fig, one_line=True)
    fig.suptitle(f"PICMUS {dataset}, elements {c0}..{c0 + cfg.m_ch - 1}: independent "
                 f"cycles, m_win={cfg.m_win}, m_win_edge={cfg.m_win_edge}", fontsize=12)
    return fig, out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("data")
    g.add_argument("--dataset", default="contrast_speckle", choices=list(picmus.DATASETS))
    g.add_argument("--depth", type=float, default=0.5, help="depth of window 0 [cm]")
    g.add_argument("--nperseg", type=int, default=256, help="samples per window")
    g.add_argument("--nperseg-fine", type=int, default=None,
                   help="samples per window in frame 3 (default: --nperseg)")
    g.add_argument("--m-ch", type=int, default=2, help="adjacent elements averaged")
    g.add_argument("--stride", type=int, default=1, help="angles between frames")
    g = ap.add_argument_group("method")
    g.add_argument("--m-win", type=int, default=ApuConfig.m_win)
    g.add_argument("--m-win-edge", type=int, default=ApuConfig.m_win_edge,
                   help="windows in frames 2 and 3; the summary runs 1..3")
    g.add_argument("--peak-k", type=int, default=ApuConfig.peak_k,
                   help="peak = mean of the k largest averaged bins")
    g.add_argument("--peak-span", type=float, default=ApuConfig.peak_half_span_hz / 1e6,
                   metavar="MHZ", help="frame-1 bins over 0 +/- this [MHz]")
    g.add_argument("--bw-nom", type=float, default=ApuConfig.bw_nominal_hz / 1e6,
                   metavar="MHZ", help="nominal band for frame 2's starting edges [MHz]")
    g = ap.add_argument_group("robustness: extra prior error")
    g.add_argument("--offset", type=float, default=0.0, metavar="MHZ")
    g.add_argument("--prior-err", type=float, nargs="+", default=[0.0], metavar="MHZ")
    g = ap.add_argument_group("run")
    g.add_argument("--seeds", type=int, default=300)
    g.add_argument("--compare", action="store_true",
                   help="summary: add the RTL per-window crossing rule (system "
                        "model's edge finders) as a comparison")
    g.add_argument("--plot", action="store_true", help="plot one cycle instead")
    g.add_argument("--compact", action="store_true",
                   help="--plot: one row, only the averaged panel of each frame")
    g.add_argument("--sequence", type=int, nargs="+", default=None, metavar="TX",
                   help="plot independent cycles started at these transmits (0-based), "
                        "one compact row each, e.g. 0 9 72")
    g.add_argument("--sequence-depths", type=float, nargs="+", default=None, metavar="CM",
                   help="with --sequence: one row per transmit x depth")
    g.add_argument("--element", type=int, default=63,
                   help="first element of the pair watched by --sequence")
    g.add_argument("--seed", type=int, default=0, help="seed for --plot")
    g.add_argument("--save", type=Path, default=None)
    a = ap.parse_args()

    cfg = ApuConfig(nperseg=a.nperseg, nperseg_fine=a.nperseg_fine, m_ch=a.m_ch,
                    m_win=a.m_win, m_win_edge=a.m_win_edge, peak_k=a.peak_k,
                    peak_half_span_hz=a.peak_span * 1e6, bw_nominal_hz=a.bw_nom * 1e6,
                    centre_offset_hz=a.offset * 1e6,
                    prior_err_left_hz=a.prior_err[0] * 1e6,
                    prior_err_right_hz=a.prior_err[-1] * 1e6,
                    edge_finder="system")   # only used by the --compare rule
    kw = dict(dataset=a.dataset, depth_cm=a.depth, nperseg=a.nperseg, angle_stride=a.stride)

    if a.sequence:
        import matplotlib
        if a.save is not None:
            matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, out = plot_picmus_sequence(
            cfg, dataset=a.dataset, starts=a.sequence,
            depths=a.sequence_depths or [a.depth], c0=a.element, nperseg=a.nperseg,
            angle_stride=a.stride)
        for tx, d, res in out:
            print(f"transmit {tx}, {d:g} cm: BW " + ", ".join(f"{b / MHZ:.3f}" for b in res.bw)
                  + f" MHz, D = {res.decimation}")
        if a.save is not None:
            a.save.mkdir(parents=True, exist_ok=True)
            out_p = a.save / (f"sequence_{a.dataset}_el{a.element}_tx"
                              + "-".join(map(str, a.sequence))
                              + (f"_d{'-'.join(f'{d:g}' for d in a.sequence_depths)}"
                                 if a.sequence_depths else f"_d{a.depth:g}") + ".png")
            fig.savefig(out_p, dpi=120)
            print(f"wrote {out_p}")
        else:
            plt.show()
        return

    if a.plot:
        import matplotlib
        if a.save is not None:
            matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, res, ref, truth, _ = plot_picmus_cycle(cfg, a.seed, compact=a.compact, **kw)
        print(f"cycle truth BW {truth.bw / MHZ:.3f} MHz [{truth.f_lo / MHZ:+.2f}, "
              f"{truth.f_hi / MHZ:+.2f}] (ensemble {ref.bw / MHZ:.3f}), "
              f"data SNR ~{ref.snr_db:.0f} dB | peak {res.peak_units - truth.level_units:+.2f} "
              f"units re cycle truth, threshold {res.abs_threshold}, BW per phase "
              + ", ".join(f"{b / MHZ:.3f}" for b in res.bw)
              + f" MHz, D = {res.decimation}" + (f" ({res.reason})" if res.failed else ""))
        if a.save is not None:
            a.save.mkdir(parents=True, exist_ok=True)
            out = a.save / (f"picmus_{a.dataset}_d{a.depth:g}_seed{a.seed}_mch{a.m_ch}"
                            f"_mw{a.m_win}_mwe{a.m_win_edge}"
                            f"{f'_nf{a.nperseg_fine}' if a.nperseg_fine else ''}"
                            f"{'_compact' if a.compact else ''}.png")
            fig.savefig(out, dpi=120)
            print(f"wrote {out}")
        else:
            plt.show()
        return

    rules = ("all", "crossing") if a.compare else ("all",)
    configs = [replace(cfg, m_win_edge=mwe, edge_slice=sl)
               for mwe in sorted({1, 2, 3, a.m_win_edge}) for sl in rules]
    rows, ref = run_picmus(configs, n_seeds=a.seeds, **kw)
    by = ["m_win_edge", "edge_slice"]
    df = add_fft_columns(summarise(rows, by), rows, by)
    tb = np.array([r["bw_true"] for r in rows if not r["failed"]])
    print(f"PICMUS {a.dataset} @ {a.depth:g} cm, {a.nperseg}-sample windows"
          f"{f' (frame 3: {a.nperseg_fine})' if a.nperseg_fine else ''}, m_ch={a.m_ch}, "
          f"m_win={a.m_win}, peak top{a.peak_k}, {a.seeds} seeds, data SNR "
          f"~{ref.snr_db:.0f} dB; cycle-truth BW {tb.mean() / MHZ:.3f} +/- "
          f"{tb.std() / MHZ:.3f} MHz")
    print("BW / FFT BW - 1 [%] (sd, 5th pct) and % cycles with D equal / larger "
          "(riskier) / smaller than the FFT's. Two FFT baselines on the "
          f"{cfg.nperseg}-point grid, same quantiser and rule: _m = frame-matched (peak "
          "from frame 1's windows, edges from frame 3's: the same data as the sparse "
          "method); no suffix = equal data (all the cycle's windows)")
    _show(df, by + ["vsFFT_m", "vsFFT_sd_m", "vsFFT_p5_m", "D_eq_m", "D_gt_m", "D_lt_m",
                    "vsFFT", "vsFFT_sd", "D_eq", "D_gt", "fail_pct"])


if __name__ == "__main__":
    main()
