"""
PICMUS data source: real channel data in place of the synthetic signal model.

Pipeline
--------
The data goes through the *same* front end the rest of the thesis uses, so
every number here is comparable with the plots made in ``thesis/simulator``:

    PICMUS RF (20.832 MHz, real)                    afe_interface_rf.load_picmus_rf_data
      -> resample to the 125 MHz ADC rate           virtual_afe.run_virtual_afe_processing
      -> ideal BPF, IQ demodulation at 5.208 MHz,
         ideal LPF, decimate by 4
      -> complex baseband at 31.25 MHz              (this module caches it)

Those two modules are imported from ``thesis/simulator/src``, found relative to
this package (``thesis/simulator/bw_sim`` -> its parent ``thesis/simulator``)
or from ``$BW_SIM_SIMULATOR_ROOT`` if set.

The baseband data of all 75 angles x 128 elements is cached as a complex64
``.npy`` under ``bw_sim/.picmus_cache/`` (~380 MB per experimental dataset, a
few seconds to build once, memory-mapped afterwards). Delete the folder to
rebuild; set ``BW_SIM_NO_CACHE=1`` to bypass it.


Ground truth
------------
Real data has no analytic spectrum, so the truth is *measured*: the Hann
periodogram of the exact samples a cycle consumes, averaged over every line in
the dataset (75 angles x 128 elements = 9600 lines). The line under test is one
of those 9600, so its influence on the reference is negligible, and averaging
~10^4 exponential looks leaves a per-bin uncertainty of ~0.04 dB. The -30 dB
edges are the *outermost* crossings of that curve, i.e. any content still above
-30 dB counts as in-band, which is the conservative definition for aliasing.

What makes the real data different (measured, see ``validate.py``)
---------------------------------------------------------------
* **The band is cut by a filter that is already in the PICMUS RF.** Every
  experimental and in-vivo set drops from ~-30 dB to below -90 dB between
  ~3.0 and ~2.8 MHz and between ~7.3 and ~7.7 MHz RF. The transducer roll-off
  reaches -30 dB right at that cliff, so the -30 dB edges are set partly by the
  transducer and partly by the acquisition filter. The Field II ``*_simu``
  sets have no cliff (smooth roll-off into a -60 dB floor).
* **No TGC.** Signal power falls ~35 dB from the surface to ~6 cm, below which
  the contrast-speckle data is noise. SNR is therefore a function of depth.
* **Frames are transmit angles.** Successive plane-wave angles (0.43 deg apart)
  give partially correlated speckle (bin-power correlation ~0.4); angles two or
  more steps apart are nearly independent (~0.1).
* Bin statistics at the spectral peak are still exponential (std/mean ~1.04),
  so the premise of the study survives contact with real data.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

import numpy as np

__all__ = [
    "SIMULATOR_ROOT",
    "DATASETS",
    "PicmusData",
    "Reference",
    "load",
    "load_rf",
    "reference",
    "draw_cycle_data",
]

SIMULATOR_ROOT = Path(os.environ.get(
    "BW_SIM_SIMULATOR_ROOT",
    Path(__file__).resolve().parent.parent,
))
CACHE_DIR = Path(__file__).resolve().parent / ".picmus_cache"

# name -> (category folder, dataset folder, file prefix). PICMUS spells it
# "distorsion"; the user-facing name uses the English spelling.
DATASETS: dict[str, tuple[str, str, str]] = {
    "contrast_speckle":           ("experiments", "contrast_speckle", "contrast_speckle_expe"),
    "resolution_distortion":      ("experiments", "resolution_distorsion", "resolution_distorsion_expe"),
    "carotid_cross":              ("in_vivo", "carotid_cross_expe", "carotid_cross_expe"),
    "carotid_long":               ("in_vivo", "carotid_long_expe", "carotid_long_expe"),
    "contrast_speckle_simu":      ("simulation", "contrast_speckle", "contrast_speckle_simu"),
    "resolution_distortion_simu": ("simulation", "resolution_distorsion", "resolution_distorsion_simu"),
}

ADC_RATE = 125e6
DECIMATION = 4

FrameMode = Literal["frames", "depth"]


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------

def _paths(name: str) -> tuple[Path, Path, Path]:
    if name not in DATASETS:
        raise KeyError(f"unknown dataset {name!r}; choose from {sorted(DATASETS)}")
    cat, folder, prefix = DATASETS[name]
    base = SIMULATOR_ROOT / "datasets" / cat / folder
    paths = (base / f"{prefix}_dataset_rf.hdf5",
             base / f"{prefix}_dataset_iq.hdf5",
             base / f"{prefix}_scan.hdf5")
    missing = [p for p in paths if not p.exists()]
    if missing:
        raise FileNotFoundError(
            "PICMUS files not found:\n  " + "\n  ".join(map(str, missing))
            + f"\n(SIMULATOR_ROOT = {SIMULATOR_ROOT}; override with $BW_SIM_SIMULATOR_ROOT)")
    return paths


def _simulator_modules():
    """Import the thesis front end (loader + virtual AFE) from simulator/src."""
    src = str(SIMULATOR_ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    from afe_interface_rf import load_picmus_rf_data      # noqa: E402
    from virtual_afe import run_virtual_afe_processing    # noqa: E402
    return load_picmus_rf_data, run_virtual_afe_processing


@dataclass(frozen=True)
class PicmusData:
    """Baseband channel data of one PICMUS acquisition."""

    name: str
    iq: np.ndarray            # (n_angles, n_elements, n_samples) complex64, raw scale
    angles: np.ndarray        # [rad]
    fs: float                 # baseband rate [Hz]
    f_demod: float            # demodulation frequency [Hz]
    c: float                  # speed of sound [m/s]
    t0: float                 # initial time [s]

    @property
    def n_angles(self) -> int:
        return self.iq.shape[0]

    @property
    def n_elements(self) -> int:
        return self.iq.shape[1]

    @property
    def n_samples(self) -> int:
        return self.iq.shape[2]

    def depth_cm(self, sample) -> np.ndarray:
        """Depth of a baseband sample index [cm] (two-way travel)."""
        t = self.t0 + np.asarray(sample, dtype=float) / self.fs
        return 0.5 * self.c * t * 100.0

    def sample_at(self, depth_cm: float) -> int:
        """First baseband sample at the given depth."""
        return int(round((2.0 * depth_cm / 100.0 / self.c - self.t0) * self.fs))


@lru_cache(maxsize=4)
def load(name: str = "contrast_speckle") -> PicmusData:
    """Load (and cache) the baseband data of every angle and element."""
    import h5py

    rf_p, iq_p, scan_p = _paths(name)
    load_rf_fn, afe_fn = _simulator_modules()
    with contextlib.redirect_stdout(io.StringIO()):
        rf, angles, _, c, fs_picmus, f_mod, t0, _, _ = load_rf_fn(rf_p, iq_p, scan_p)

    fs = ADC_RATE / DECIMATION
    cache = CACHE_DIR / f"{name}_adc{int(ADC_RATE)}_dec{DECIMATION}.npy"
    use_cache = not os.environ.get("BW_SIM_NO_CACHE")

    iq = None
    if use_cache and cache.exists():
        iq = np.load(cache, mmap_mode="r")
        if iq.shape[:2] != rf.shape[:2]:
            iq = None
    if iq is None:
        out = []
        for a in range(rf.shape[0]):
            with contextlib.redirect_stdout(io.StringIO()):
                dec, _, fs_new = afe_fn(rf_data=rf, angle_index=a, fs_picmus=fs_picmus,
                                        modulation_frequency=f_mod,
                                        decimation_factor=DECIMATION,
                                        adc_sample_rate=ADC_RATE)
            assert abs(fs_new - fs) < 1.0
            out.append(dec.T.astype(np.complex64))        # (elements, samples)
        iq = np.stack(out)
        if use_cache:
            CACHE_DIR.mkdir(exist_ok=True)
            np.save(cache, iq)
            iq = np.load(cache, mmap_mode="r")

    return PicmusData(name=name, iq=iq, angles=np.asarray(angles, dtype=float),
                      fs=fs, f_demod=float(f_mod), c=float(c), t0=float(t0))


def load_rf(name: str, angle_index: int) -> tuple[np.ndarray, float]:
    """Raw PICMUS RF of one angle, (n_elements, n_samples), and its rate."""
    import h5py

    rf_p, _, _ = _paths(name)
    with h5py.File(rf_p, "r") as f:
        g = f["/US/US_DATASET0000"]
        return g["data/real"][angle_index], float(g["sampling_frequency"][0])


# ---------------------------------------------------------------------------
# ground truth
# ---------------------------------------------------------------------------

def _hann(n: int) -> np.ndarray:
    """Periodic Hann, the taper the FPGA model uses by default."""
    return 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(n) / n)


def _outer_crossings(f: np.ndarray, db: np.ndarray, drop_db: float) -> tuple[float, float]:
    """Outermost -drop_db crossings of a peak-normalised dB curve."""
    target = -drop_db
    above = db >= target
    i0 = int(np.argmax(above))
    i1 = len(above) - 1 - int(np.argmax(above[::-1]))
    if i0 == 0 or i1 == len(db) - 1:
        raise ValueError(f"spectrum does not fall below -{drop_db} dB inside +/-fs/2")

    def _interp(ia: int, ib: int) -> float:
        da, db_ = db[ia] - target, db[ib] - target
        return float(f[ia] + da / (da - db_) * (f[ib] - f[ia]))

    return _interp(i0 - 1, i0), _interp(i1 + 1, i1)


@dataclass(frozen=True)
class Reference:
    """Measured ground truth for one depth span of one dataset."""

    dataset: str
    start: int                 # first sample of the span
    span: int                  # samples per line that went into the reference
    depth_cm: float            # depth at the centre of the span
    fs: float
    f_hz: np.ndarray           # dense frequency grid (baseband)
    psd_db: np.ndarray         # line-averaged periodogram, peak = 0 dB
    f_lo: float                # -drop_db edges [Hz]
    f_hi: float
    f_lo6: float               # -6 dB edges [Hz]
    f_hi6: float
    rms: float                 # RMS of the span over all lines (raw scale)
    deep_rms: float            # RMS of the deepest 512 samples (noise-floor proxy)
    n_lines: int
    drop_db: float = 30.0

    @property
    def bw(self) -> float:
        return self.f_hi - self.f_lo

    @property
    def centre(self) -> float:
        """Midpoint of the -6 dB band (robust to the ripple on top)."""
        return 0.5 * (self.f_lo6 + self.f_hi6)

    @property
    def sigma_equiv(self) -> float:
        """Gaussian sigma with the same -6 dB width -- a nominal width only."""
        from .signal_model import HALF_WIDTH_6DB
        return (self.f_hi6 - self.f_lo6) / (2.0 * HALF_WIDTH_6DB)

    @property
    def snr_db(self) -> float:
        """Span power over the deep-region power -- an SNR *lower* bound if the
        deep region still holds signal."""
        return float(20.0 * np.log10(self.rms / self.deep_rms))

    def scene(self):
        """The truth + prior the APU cycle runs against."""
        from .apu import Scene
        return Scene(fs=self.fs, f_lo_true=self.f_lo, f_hi_true=self.f_hi,
                     centre_true=self.centre)


def reference(data: PicmusData, start: int, span: int, *, drop_db: float = 30.0,
              nfft: int | None = None, max_lines: int | None = None) -> Reference:
    """Line-averaged Hann periodogram of samples [start, start+span)."""
    if start < 0 or start + span > data.n_samples:
        raise ValueError(f"span [{start}, {start + span}) outside 0..{data.n_samples}")
    x = np.asarray(data.iq[:, :, start:start + span]).reshape(-1, span)
    if max_lines is not None and len(x) > max_lines:
        x = x[np.linspace(0, len(x) - 1, max_lines).astype(int)]
    nfft = nfft or max(8 * span, 4096)
    w = _hann(span)
    p = np.zeros(nfft)
    for chunk in np.array_split(x, max(1, len(x) // 512)):
        p += (np.abs(np.fft.fft(chunk * w, nfft, axis=1)) ** 2).sum(axis=0)
    p = np.fft.fftshift(p)
    f = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / data.fs))
    db = 10.0 * np.log10(p / p.max())
    f_lo, f_hi = _outer_crossings(f, db, drop_db)
    f_lo6, f_hi6 = _outer_crossings(f, db, 6.0)

    deep = np.asarray(data.iq[:, :, -512:])
    return Reference(
        dataset=data.name, start=start, span=span,
        depth_cm=float(data.depth_cm(start + span / 2)), fs=data.fs,
        f_hz=f, psd_db=db, f_lo=f_lo, f_hi=f_hi, f_lo6=f_lo6, f_hi6=f_hi6,
        rms=float(np.sqrt(np.mean(np.abs(x) ** 2))),
        deep_rms=float(np.sqrt(np.mean(np.abs(deep) ** 2))),
        n_lines=len(x), drop_db=drop_db,
    )


def cycle_span(mode: FrameMode, n_windows: int, nperseg: int) -> int:
    """Samples per line a cycle consumes, which is what the reference covers."""
    return nperseg if mode == "frames" else n_windows * nperseg


# ---------------------------------------------------------------------------
# drawing cycles
# ---------------------------------------------------------------------------

def draw_cycle_data(
    data: PicmusData,
    ref: Reference,
    *,
    n_windows: int,
    nperseg: int,
    n_channels: int,
    rng: np.random.Generator,
    mode: FrameMode = "frames",
    angle_stride: int = 1,
    snr_db: float | None = None,
) -> np.ndarray:
    """Windows for one cycle, shape (n_channels, n_windows, nperseg).

    ``frames`` : window w is the same depth span, received on the next
                 transmit -- angle ``a0 + w*angle_stride``. This is what
                 "spread the work over several frames" means on a plane-wave
                 system: the APU reprograms the bins between transmits.
    ``depth``  : window w is the next ``nperseg`` samples along the *same*
                 line (the convention of ``iterative_refinement_plots.py``).
                 Without TGC the level drops along the line, so the threshold
                 carried from the PEAK windows is applied to weaker windows.

    Channels are ``n_channels`` adjacent elements starting at a random element
    (what ``AVG_EN`` pairs up). The whole cycle is scaled by one constant,
    ``1 / ref.rms``, so it has unit mean power at this depth -- a fixed gain,
    never per window (Finding 5). ``snr_db`` adds white complex noise on top of
    the noise already in the data, relative to that unit power.

    One draw from ``rng`` per call, so the same seed yields the same lines for
    every configuration (common random numbers).
    """
    if mode == "frames":
        need = (n_windows - 1) * angle_stride + 1
        if need > data.n_angles:
            raise ValueError(f"{n_windows} frames at stride {angle_stride} need "
                             f"{need} angles, dataset has {data.n_angles}")
        a0 = int(rng.integers(0, data.n_angles - need + 1))
        c0 = int(rng.integers(0, data.n_elements - n_channels + 1))
        s0 = ref.start
        out = np.stack([
            np.asarray(data.iq[a0 + w * angle_stride, c0:c0 + n_channels,
                               s0:s0 + nperseg])
            for w in range(n_windows)
        ], axis=1)
    elif mode == "depth":
        if ref.start + n_windows * nperseg > data.n_samples:
            raise ValueError("not enough samples along the line for this cycle")
        a0 = int(rng.integers(0, data.n_angles))
        c0 = int(rng.integers(0, data.n_elements - n_channels + 1))
        seg = np.asarray(data.iq[a0, c0:c0 + n_channels,
                                 ref.start:ref.start + n_windows * nperseg])
        out = seg.reshape(n_channels, n_windows, nperseg)
    else:
        raise ValueError(f"unknown mode {mode!r}")

    out = out.astype(np.complex128) / ref.rms
    if snr_db is not None:
        sigma = np.sqrt(10.0 ** (-snr_db / 10.0) / 2.0)
        out = out + sigma * (rng.standard_normal(out.shape)
                             + 1j * rng.standard_normal(out.shape))
    return out
