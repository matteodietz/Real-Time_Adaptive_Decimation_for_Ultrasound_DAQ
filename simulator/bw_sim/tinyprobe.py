"""
TinyProbe recordings through the same system model as PICMUS.

Data: ``Bachelorarbeit/TinyProbe/host_pc/tipy/data/<acquisition>/doppler.h5`` (override the
root with ``$BW_SIM_TINYPROBE_ROOT``), ``rf_data`` = (shots, channels, samples)
real RF from a 10-bit ADC at 10 MHz (``afe_clk_hispeed`` false), transducer
pulse 2.25 MHz. Shots come in frames of ``num_shots`` (75 at 0.7 ms) -- one
frame per ``metadata/frame_timestamps`` entry, about 16.6 frames/s.

Front end (what LtL would do before the estimator): per shot, subtract the
mean, analytic signal (Hilbert), mix down by the pulse frequency f0 -- exactly
TinyProbe's ``doppler_new.demodulate_doppler_iq`` -- giving complex baseband
at 10 MHz (0 Hz = f0, RF = baseband + f0). The two channels are averaged in IQ
(m_ch = 2). One constant gain for the whole recording (unit mean power over
the analysis windows), never per shot.

Mapping onto the cycle: cycle k uses Doppler frame k (or every ``every``-th);
its windows are consecutive shots of that frame, each one 256-sample window
starting at ``start`` (the echoes sit in samples ~120-260 of the 400; before
that the transmit, after that noise). Frame 1 (PEAK) takes shots 0..m_win-1,
frame 2 the next m_win_edge, frame 3 the next m_win_edge. Bin powers: the
same streaming DFT + Q.56 + 3*floor(log2) as ``picmus_cycle``.

Peak-to-floor is only ~20-23 dB per shot (front end misconfigured for this
recording, per the supervisor), so the -30 dB band is below the noise floor:
these runs use ``threshold_drop = 20``. The method is otherwise unchanged.

Run::

    python -m bw_sim.adapt tinyprobe                       # timeline + 3 compact cycles
    python -m bw_sim.adapt tinyprobe --every 5 --show 0 50 99 --save plots

Defaults for this recording: see ``default_config`` (20 dB drop, 0.5 MHz peak
span, 25 windows per frame).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
from scipy import signal

from .apu import ApuConfig, Scene, run_cycle
from .fft_baseline import fft_estimate
from .fpga_model import BinMeasurement
from .picmus_cycle import cycle_truth, hw_log_power, score, sparse_dft

MHZ = 1e6
DEFAULT_ACQ = "acquisition_20260827_174247"     # beat phantom
DATA_ROOT = Path(os.environ.get(
    "BW_SIM_TINYPROBE_ROOT",
    Path(__file__).resolve().parents[3] / "TinyProbe" / "host_pc" / "tipy" / "data"))  # Bachelorarbeit/TinyProbe


@dataclass(frozen=True)
class TinyProbeData:
    name: str
    rf: np.ndarray            # (frames, shots, channels, samples), float32, ADC codes
    t: np.ndarray             # frame timestamps [s] from the first frame
    fs: float
    f0: float                 # demodulation frequency = transmit pulse frequency
    prf: float


def _json(path: Path) -> dict:
    """modality_config.json has // comments."""
    return json.loads(re.sub(r"//[^\n]*", "", path.read_text()))


@lru_cache(maxsize=4)
def load(name: str = DEFAULT_ACQ, block: str = "doppler") -> TinyProbeData:
    import h5py
    d = DATA_ROOT / name
    cfg = _json(d / "modality_config.json")[block]
    with h5py.File(d / f"{block}.h5") as h:
        rf = h["rf_data"][:]
        t = h["metadata/frame_timestamps"][:]
    n_shots = int(cfg["fpga"]["num_shots"])
    rf = rf.reshape(-1, n_shots, *rf.shape[1:])
    fs = 30e6 if cfg["fpga"]["afe_clk_hispeed"] else 10e6     # as tipy.tools.doppler_new
    return TinyProbeData(name=name, rf=rf, t=t - t[0], fs=fs,
                         f0=float(cfg["tx"]["pulse_freq_hz"]),
                         prf=1e3 / float(cfg["fpga"]["shot_period_ms"]))


def demodulate(rf: np.ndarray, fs: float, f0: float) -> np.ndarray:
    """Real RF (..., samples) -> complex baseband, 0 Hz = f0."""
    x = rf.astype(np.float64)
    x = x - x.mean(axis=-1, keepdims=True)
    n = np.arange(x.shape[-1])
    return signal.hilbert(x, axis=-1) * np.exp(-2j * np.pi * f0 * n / fs)


@dataclass(frozen=True)
class TinyProbeReference:
    """The recording, demodulated, channel-averaged and scaled once."""
    data: TinyProbeData
    iq: np.ndarray            # (frames, shots, samples) complex, scaled
    start: int
    nperseg: int
    m_ch: int
    scale: float

    @property
    def fs(self) -> float:
        return self.data.fs


@lru_cache(maxsize=4)
def reference(name: str = DEFAULT_ACQ, start: int = 120, nperseg: int = 256,
              m_ch: int = 2) -> TinyProbeReference:
    data = load(name)
    if start + nperseg > data.rf.shape[-1]:
        raise ValueError("window runs past the recorded samples")
    iq = demodulate(data.rf[:, :, :m_ch], data.fs, data.f0).mean(axis=2)
    seg = iq[..., start:start + nperseg]
    scale = 1.0 / float(np.sqrt(np.mean(np.abs(seg) ** 2)))
    return TinyProbeReference(data=data, iq=iq * scale, start=start, nperseg=nperseg,
                              m_ch=m_ch, scale=scale)


class TinyProbeSource:
    """``apu.BinSource``: cycle on Doppler frame ``frame_idx``; window w of
    algorithm frame f is a consecutive shot of that Doppler frame."""

    def __init__(self, ref: TinyProbeReference, frame_idx: int, cfg: ApuConfig):
        self.ref = ref
        self.frame_idx = frame_idx
        self.offsets = (0, cfg.m_win, cfg.m_win + cfg.m_win_edge)
        need = cfg.m_win + 2 * cfg.m_win_edge
        if need > ref.iq.shape[1]:
            raise ValueError(f"a cycle needs {need} shots, a frame has {ref.iq.shape[1]}")

    def nperseg(self, frame: int) -> int:
        return self.ref.nperseg

    def power_scale(self, n: int) -> float:
        return 1.0

    def iq(self, frame: int, window: int) -> np.ndarray:
        s = self.ref.start
        return self.ref.iq[self.frame_idx, self.offsets[frame] + window,
                           s:s + self.ref.nperseg]

    def measure(self, freq_hz, frame: int, window: int) -> BinMeasurement:
        f = np.asarray(freq_hz, dtype=float)
        a = sparse_dft(self.iq(frame, window), f, self.ref.fs)
        return BinMeasurement(bin_hz=f, log_power=hw_log_power(a))

    def dense_power(self, f: np.ndarray, frame: int, window: int) -> np.ndarray:
        return np.abs(sparse_dft(self.iq(frame, window), f, self.ref.fs)) ** 2


def default_config(**kw) -> ApuConfig:
    """The frozen defaults, adapted to this recording (2026-11-26):

    * ``threshold_drop`` 20: peak-to-floor is only ~20-23 dB per shot;
    * ``peak_half_span_hz`` 0.5 MHz: the PICMUS span (1.5 MHz) scaled by
      10/31.25, i.e. the same rule -- frame-1 bins ~1 FFT bin apart (fs/N =
      39 kHz here, 122 kHz on PICMUS). With 1.5 MHz the 130 kHz spacing misses
      the top of the spectrum, the peak comes out ~3 dB below the FFT's and,
      with the floor only ~2 dB under the threshold, floor bins become the
      outermost crossings (upper edge 3.8 vs 2.8 MHz);
    * ``m_win = m_win_edge = 25``: one Doppler frame (75 shots) per cycle.
      With 3 windows the -20 dB edges of both methods scatter by ~0.8 MHz.
    """
    kw.setdefault("threshold_drop", 20)
    kw.setdefault("peak_half_span_hz", 0.5e6)
    kw.setdefault("m_win", 25)
    kw.setdefault("m_win_edge", 25)
    return ApuConfig(m_ch=2, **kw)


def _scene(ref: TinyProbeReference, truth) -> Scene:
    return Scene(fs=ref.fs, f_lo_true=truth.f_lo, f_hi_true=truth.f_hi,
                 centre_true=0.5 * (truth.f_lo + truth.f_hi),
                 peak_units_true=truth.level_units)


def run(cfg: ApuConfig, *, name: str = DEFAULT_ACQ, every: int = 1, start: int = 120,
        first: int = 0, n_cycles: int | None = None) -> list[dict]:
    """One independent cycle per Doppler frame (every ``every``-th, from
    ``first``, at most ``n_cycles``)."""
    ref = reference(name, start, cfg.nperseg, cfg.m_ch)
    out = []
    frames = range(first, ref.iq.shape[0], every)
    if n_cycles is not None:
        frames = frames[:n_cycles]
    for fi in frames:
        src = TinyProbeSource(ref, fi, cfg)
        truth = cycle_truth(src, cfg, drop_db=cfg.threshold_drop)
        res = score(run_cycle(src, _scene(ref, truth), cfg), truth, ref.fs)
        fft = fft_estimate(src, cfg, ref.fs, matched=True)
        out.append(dict(
            cycle=len(out), frame=fi, t=float(ref.data.t[fi]), label="", res=res,
            bw=np.nan if res.failed else res.bw[-1], d=res.decimation,
            f_lo=np.nan if res.failed else res.f_left[-1],
            f_hi=np.nan if res.failed else res.f_right[-1],
            bw_ref=fft.bw, d_ref=fft.decimation, f_lo_ref=fft.f_lo, f_hi_ref=fft.f_hi,
            level_db=10 * np.log10(truth.mean_pow.max()), fs=ref.fs, f0=ref.data.f0))
    return out


def plot_cycle(cfg: ApuConfig, frame_idx: int, *, name: str = DEFAULT_ACQ, start: int = 120,
               compact: bool = True, container=None, legend: bool = True,
               title: str | None = None, span_hz: float = 3.0e6,
               style: dict | None = None):
    """One cycle on Doppler frame ``frame_idx``: the ``synth_cycle --plot`` figure."""
    from .synth_cycle import QUANT_CENTRE_UNITS, PlotView, plot_cycle_view
    ref = reference(name, start, cfg.nperseg, cfg.m_ch)
    src = TinyProbeSource(ref, frame_idx, cfg)
    truth = cycle_truth(src, cfg, drop_db=cfg.threshold_drop)
    trace: list[dict] = []
    res = score(run_cycle(src, _scene(ref, truth), cfg, debug_trace=trace), truth, ref.fs)
    f = np.linspace(-span_hz, span_hz, 1500)
    peak = truth.mean_pow.max()
    view = PlotView(
        f=f, expected=np.interp(f, truth.f_hz, truth.mean_pow) / peak,
        dense=lambda fr, w: src.dense_power(f, fr, w) / peak,
        level_units=truth.level_units, edges=(truth.f_lo, truth.f_hi),
        y_floor=-40.0,
        title=(f"TinyProbe {name}, Doppler frame {frame_idx} "
               f"(t = {ref.data.t[frame_idx]:.1f} s), baseband re {ref.data.f0 / MHZ:g} MHz"),
        fs=ref.fs, quant_offset=QUANT_CENTRE_UNITS)
    fig = plot_cycle_view(view, cfg, res, trace, frame_idx, compact=compact,
                          container=container, legend=legend, title=title,
                          style=style)
    return fig, res, truth


# ---------------------------------------------------------------------------
# A-mode recordings: no Doppler frames, handled like PICMUS
# ---------------------------------------------------------------------------
#
# ``a_mode.h5``: rf_data = (shots, channels, samples), one transmit per shot.
# Mapping as ``picmus_cycle.PicmusSystemSource``: frame f of a cycle = shot
# a0 + f, window k = the k-th consecutive N-sample segment in depth from
# ``start``, m_ch adjacent channels averaged in IQ. Cycle k uses shots
# 3k..3k+2. Same front end as the Doppler path (DC removal, Hilbert, mix by
# f0), one constant gain for the recording (unit mean power over the analysis
# segments of all shots and channels), plus an RF high-pass (``AMODE_HP_HZ``).

# RF high-pass for the A-mode path (the AFE has one too): removes a ~0.25 MHz
# interference line, present even in the noise-only samples, that sat at about
# -25 dB and became the left -30 dB edge (0.2 MHz RF). The left edge then lands
# at 0.73-0.77 MHz RF for any cutoff from 0.4 to 0.8 MHz (161428, all channel
# pairs), so it is set by the transducer, not by this filter.
AMODE_HP_HZ = 0.5e6


@dataclass(frozen=True)
class AModeReference:
    name: str
    iq: np.ndarray            # (shots, channels, samples) complex64, scaled
    t: np.ndarray | None      # shot timestamps [s] from the first shot, if recorded
    fs: float
    f0: float
    start: int
    nperseg: int
    n_windows: int
    m_ch: int
    scale: float


@lru_cache(maxsize=2)
def amode_reference(name: str, start: int, nperseg: int = 256, n_windows: int = 3,
                    m_ch: int = 2, hp_hz: float | None = AMODE_HP_HZ) -> AModeReference:
    """``hp_hz``: RF high-pass (4th-order Butterworth, zero phase), as the AFE's
    own high-pass would apply; None = DC removal only."""
    import h5py
    d = DATA_ROOT / name
    cfg = _json(d / "modality_config.json")["a_mode"]
    with h5py.File(d / "a_mode.h5") as h:
        rf = h["rf_data"][:]
        t = h["metadata/frame_timestamps"][:] if "metadata/frame_timestamps" in h else None
    fs = 30e6 if cfg["fpga"]["afe_clk_hispeed"] else 10e6
    f0 = float(cfg["tx"]["pulse_freq_hz"])
    end = start + n_windows * nperseg
    if end > rf.shape[-1]:
        raise ValueError(f"{n_windows} windows of {nperseg} from {start} run past "
                         f"the {rf.shape[-1]} recorded samples")
    if hp_hz:
        sos = signal.butter(4, hp_hz, "highpass", fs=fs, output="sos")
        rf = signal.sosfiltfilt(sos, rf.astype(np.float64), axis=-1)
    iq = demodulate(rf, fs, f0).astype(np.complex64)
    scale = 1.0 / float(np.sqrt(np.mean(np.abs(iq[..., start:end]) ** 2)))
    return AModeReference(name=name, iq=iq * np.float32(scale),
                          t=None if t is None or len(t) != rf.shape[0] else t - t[0],
                          fs=fs, f0=f0, start=start, nperseg=nperseg, n_windows=n_windows,
                          m_ch=m_ch, scale=scale)


class AModeSource:
    """``apu.BinSource``: frame f = shot a0 + f, window k = k-th depth segment,
    channels c0..c0+m_ch-1 averaged."""

    def __init__(self, ref: AModeReference, a0: int, c0: int):
        if a0 + 3 > ref.iq.shape[0]:
            raise ValueError("cycle runs past the last shot")
        self.ref, self.a0, self.c0 = ref, a0, c0

    def nperseg(self, frame: int) -> int:
        return self.ref.nperseg

    def power_scale(self, n: int) -> float:
        return 1.0

    def iq(self, frame: int, window: int) -> np.ndarray:
        r = self.ref
        if window >= r.n_windows:
            raise ValueError(f"window {window}: the reference covers {r.n_windows}")
        s = r.start + window * r.nperseg
        x = r.iq[self.a0 + frame, self.c0:self.c0 + r.m_ch, s:s + r.nperseg]
        return x.astype(np.complex128).mean(axis=0)

    def measure(self, freq_hz, frame: int, window: int) -> BinMeasurement:
        f = np.asarray(freq_hz, dtype=float)
        return BinMeasurement(bin_hz=f, log_power=hw_log_power(
            sparse_dft(self.iq(frame, window), f, self.ref.fs)))

    def dense_power(self, f: np.ndarray, frame: int, window: int) -> np.ndarray:
        return np.abs(sparse_dft(self.iq(frame, window), f, self.ref.fs)) ** 2


def amode_config(fs: float, **kw) -> ApuConfig:
    """PICMUS defaults (m_win = m_win_edge = 3, -30 dB); the frame-1 span scaled
    with fs as for the Doppler path (1.5 MHz at 31.25 MHz -> ~1 FFT bin spacing)."""
    kw.setdefault("peak_half_span_hz", 1.5e6 * fs / 31.25e6)
    return ApuConfig(m_ch=2, **kw)


def run_amode(cfg: ApuConfig, *, name: str, start: int, element: int = 0, first: int = 0,
              n_cycles: int | None = None, hp_hz: float | None = AMODE_HP_HZ) -> list[dict]:
    """One cycle per 3 consecutive shots (from shot ``first``) of channel pair
    ``element``."""
    ref = amode_reference(name, start, cfg.nperseg, max(cfg.m_win, cfg.m_win_edge), cfg.m_ch,
                          hp_hz)
    a0s = range(first, ref.iq.shape[0] - 2, 3)
    if n_cycles is not None:
        a0s = a0s[:n_cycles]
    out = []
    for a0 in a0s:
        src = AModeSource(ref, a0, element)
        truth = cycle_truth(src, cfg, drop_db=cfg.threshold_drop)
        res = score(run_cycle(src, _scene(ref, truth), cfg), truth, ref.fs)
        fft = fft_estimate(src, cfg, ref.fs, matched=True)
        out.append(dict(
            cycle=len(out), a0=a0, t=np.nan if ref.t is None else float(ref.t[a0]),
            label="", res=res, bw=np.nan if res.failed else res.bw[-1], d=res.decimation,
            f_lo=np.nan if res.failed else res.f_left[-1],
            f_hi=np.nan if res.failed else res.f_right[-1],
            bw_ref=fft.bw, d_ref=fft.decimation, f_lo_ref=fft.f_lo, f_hi_ref=fft.f_hi,
            fs=ref.fs, f0=ref.f0, f_c=ref.f0))
    return out


def plot_amode_cycle(cfg: ApuConfig, a0: int, *, name: str, start: int, element: int = 0,
                     compact: bool = True, container=None, legend: bool = True,
                     title: str | None = None, span_hz: float = 3.0e6,
                     hp_hz: float | None = AMODE_HP_HZ, style: dict | None = None):
    """One A-mode cycle (shots a0..a0+2): the ``synth_cycle --plot`` figure."""
    from .synth_cycle import QUANT_CENTRE_UNITS, PlotView, plot_cycle_view
    ref = amode_reference(name, start, cfg.nperseg, max(cfg.m_win, cfg.m_win_edge), cfg.m_ch,
                          hp_hz)
    src = AModeSource(ref, a0, element)
    truth = cycle_truth(src, cfg, drop_db=cfg.threshold_drop)
    trace: list[dict] = []
    res = score(run_cycle(src, _scene(ref, truth), cfg, debug_trace=trace), truth, ref.fs)
    f = np.linspace(-span_hz, span_hz, 1500)
    peak = truth.mean_pow.max()
    view = PlotView(
        f=f, expected=np.interp(f, truth.f_hz, truth.mean_pow) / peak,
        dense=lambda fr, w: src.dense_power(f, fr, w) / peak,
        level_units=truth.level_units, edges=(truth.f_lo, truth.f_hi),
        y_floor=-60.0,
        title=(f"TinyProbe A-mode {name}, shots {a0}-{a0 + 2}, channels {element}-"
               f"{element + cfg.m_ch - 1}, baseband re {ref.f0 / MHZ:g} MHz"),
        fs=ref.fs, quant_offset=QUANT_CENTRE_UNITS)
    fig = plot_cycle_view(view, cfg, res, trace, a0, compact=compact,
                          container=container, legend=legend, title=title,
                          style=style)
    return fig, res, truth
