"""
Minimal frequency-domain signal model for developing the refinement algorithm.

No time signal and no DFT: the model directly returns the power each sparse
bin would report in a given window. That is all the bandwidth estimator ever
sees, so it is all the algorithm work needs. Realism is added later, one
feature at a time, only where it changes which method wins.

Model
-----
Expected power at frequency f (linear, signal peak = 1)::

    E[P(f)] = S(f) + N
    S(f)    = exp(-(f - f_c)^2 / (2 sigma^2))        Gaussian band
    N       = 10^(-snr_db / 10)                      white floor

``snr_db`` is the **peak-to-floor** ratio of the spectrum, the number that
matters against a -30 dB threshold: below ~30 dB the -30 dB point is buried.

What one window reports at frequency f, by ``noise``:

``exponential`` (default)
    P = E[P(f)] * X,  X ~ Exp(1). The periodogram of *any* noise-like signal
    (speckle, scattering, broadband noise) behaves like this: std = mean,
    ~5.6 dB of swing per bin, a long upper tail. This is what produces the
    max bias and the first-crossing bias the study is about.
``gaussian_db``
    P_dB = E[P_dB(f)] + N(0, sigma_db). Symmetric scatter in dB, no tail.
    The default sigma_db = 5.57 dB matches the exponential's spread in dB, so
    switching models changes the *shape* of the scatter, not its size.
``none``
    P = E[P(f)]. Deterministic; isolates quantisation and bin placement.

Hardware view: ``log_power`` converts to the FPGA's ``3*floor(log2(.))`` units
(1 unit ~ 0.997 dB), with the expected signal peak at ``level_units``.

Pairing and its limits
----------------------
Each window's scatter is one random realisation on a fine frequency grid
(``grid_hz``, default 1 kHz), seeded by (seed, window). A bin reads the grid
point nearest to it. Two configurations that put a bin at the same frequency in
the same window therefore see the *same* value -- comparisons are paired
(common random numbers).

Grid points are independent, so bins are independent however close they are.
A real 256-point Hann DFT correlates bins closer than ~2*fs/N (~250 kHz at
31.25 MHz), which this model does not do yet. Treat results that depend on
packing many bins into a narrow bracket with that in mind.

Run::

    python -m bw_sim.synthetic_signal                         # defaults, show
    python -m bw_sim.synthetic_signal --snr 35 --noise gaussian_db --windows 8
    python -m bw_sim.synthetic_signal --noise none --save plots
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np

NoiseModel = Literal["exponential", "gaussian_db", "none"]

__all__ = ["SpectrumModel", "SyntheticSource", "half_width_factor"]

EXP_STD_DB = 5.57          # std of 10*log10(X), X ~ Exp(1)  (= pi/sqrt(6) * 10/ln10)


def half_width_factor(drop_db: float) -> float:
    """Half width of a Gaussian power spectrum at -drop_db, in sigmas."""
    return float(np.sqrt(2.0 * np.log(10.0 ** (drop_db / 10.0))))


@dataclass(frozen=True)
class SpectrumModel:
    """The true spectrum, the noise floor and the scatter model."""

    fs: float = 31.25e6               # baseband sample rate [Hz] -- sets the decimation scale
    centre_hz: float = 0.0            # band centre (baseband) [Hz]
    sigma_hz: float = 0.5e6           # Gaussian sigma; 0.5 MHz ~ the PICMUS -6 dB width
    snr_db: float = 40.0              # peak-to-floor ratio [dB]
    noise: NoiseModel = "exponential"
    sigma_db: float = EXP_STD_DB      # spread for gaussian_db [dB]
    quantise: bool = True             # 3*floor(log2) like the RTL; False -> 3*log2
    level_units: float = 150.0        # expected signal peak in log units
    power_max: int = 255              # 8-bit log-power output

    # -- truth --------------------------------------------------------------
    @property
    def floor(self) -> float:
        """Noise-floor power, linear, relative to the signal peak."""
        return 10.0 ** (-self.snr_db / 10.0)

    def signal(self, f) -> np.ndarray:
        f = np.asarray(f, dtype=float)
        return np.exp(-((f - self.centre_hz) ** 2) / (2.0 * self.sigma_hz ** 2))

    def expected(self, f) -> np.ndarray:
        """E[P(f)] = signal + floor, linear."""
        return self.signal(f) + self.floor

    def true_edges(self, drop_db: float = 30.0) -> tuple[float, float]:
        """Ground truth: the -drop_db edges of the *signal* (analytic).

        The floor is not part of the band. If it sits near or above -drop_db
        the measured spectrum cannot reach the threshold; that is a property
        of the measurement, not of the truth.
        """
        hw = half_width_factor(drop_db) * self.sigma_hz
        return self.centre_hz - hw, self.centre_hz + hw

    def expected_edges(self, drop_db: float = 30.0) -> tuple[float, float] | None:
        """Where the *expected* spectrum (signal + floor) crosses -drop_db
        relative to its own peak -- what a perfect, noise-free averager would
        find. None if the floor never lets it get that low."""
        peak = 1.0 + self.floor
        target = peak * 10.0 ** (-drop_db / 10.0) - self.floor
        if target <= 0.0:
            return None
        hw = self.sigma_hz * np.sqrt(-2.0 * np.log(target))
        return self.centre_hz - hw, self.centre_hz + hw

    @property
    def bw_true(self) -> float:
        lo, hi = self.true_edges()
        return hi - lo

    @property
    def total_snr_db(self) -> float:
        """Equivalent total-power SNR over the full band +/-fs/2."""
        sig = np.sqrt(2.0 * np.pi) * self.sigma_hz
        return float(10.0 * np.log10(sig / (self.floor * self.fs)))

    # -- unit conversion ----------------------------------------------------
    def to_units(self, p) -> np.ndarray:
        """Linear power (peak = 1) -> FPGA log units."""
        x = np.log2(np.maximum(np.asarray(p, dtype=float), 1e-300)) + self.level_units / 3.0
        u = 3.0 * (np.floor(x) if self.quantise else x)
        return np.clip(u, 0, self.power_max)

    def from_units(self, u) -> np.ndarray:
        return 2.0 ** ((np.asarray(u, dtype=float) - self.level_units) / 3.0)

    # -- what run_cycle is measured against -----------------------------------
    def scene(self, drop_db: float = 30.0):
        """``apu.Scene`` for this model: analytic truth.

        The APU's prior errors are set in ``ApuConfig`` (centre_offset_hz,
        prior_err_left_hz / prior_err_right_hz). The
        true peak is the *signal* peak, ``level_units``, consistent with
        ``true_edges`` being the signal's own -drop_db points.
        """
        from .apu import Scene
        lo, hi = self.true_edges(drop_db)
        return Scene(fs=self.fs, f_lo_true=lo, f_hi_true=hi,
                     centre_true=self.centre_hz,
                     peak_units_true=self.level_units)


class SyntheticSource:
    """Per-window bin measurements for one seed.

    A realisation is addressed by (frame, window): a frame is one acquisition
    on one bin set, its windows are consecutive segments of it (see the
    module docstring of ``apu``). ``power`` / ``log_power`` / ``measure`` are
    deterministic in (seed, frame, window, bin frequency), so every
    configuration sees identical draws. In this model every (frame, window) is
    an independent draw at the same level; real data would add a level drop
    and a downshift across the windows of a frame (no TGC).
    """

    def __init__(self, model: SpectrumModel, seed: int = 0, grid_hz: float = 1e3):
        self.model = model
        self.seed = int(seed)
        self.grid_hz = float(grid_hz)
        self._n = int(np.ceil(model.fs / grid_hz))
        self._cache: dict[tuple[int, int], np.ndarray] = {}

    def _scatter(self, frame: int, window: int) -> np.ndarray:
        """Multiplicative scatter on the whole grid for (frame, window)."""
        key = (int(frame), int(window))
        if key not in self._cache:
            rng = np.random.default_rng([self.seed, *key])
            m = self.model
            if m.noise == "exponential":
                s = rng.exponential(1.0, self._n)
            elif m.noise == "gaussian_db":
                s = 10.0 ** (m.sigma_db * rng.standard_normal(self._n) / 10.0)
            elif m.noise == "none":
                s = np.ones(self._n)
            else:
                raise ValueError(f"unknown noise model {m.noise!r}")
            if len(self._cache) > 64:
                self._cache.clear()
            self._cache[key] = s
        return self._cache[key]

    def _grid_index(self, bins_hz) -> np.ndarray:
        f = np.asarray(bins_hz, dtype=float)
        # wrap into [-fs/2, fs/2) as the DFT would, then onto the grid
        f = (f + self.model.fs / 2.0) % self.model.fs
        return np.minimum(np.rint(f / self.grid_hz).astype(int), self._n - 1)

    def power(self, bins_hz, frame: int, window: int = 0) -> np.ndarray:
        """Linear power (signal peak = 1) at each bin in (frame, window)."""
        return (self.model.expected(bins_hz)
                * self._scatter(frame, window)[self._grid_index(bins_hz)])

    def log_power(self, bins_hz, frame: int, window: int = 0) -> np.ndarray:
        """What the FPGA reports: 3*floor(log2) units (or 3*log2 if not quantised)."""
        return self.model.to_units(self.power(bins_hz, frame, window))

    def measure(self, bins_hz, frame: int, window: int):
        """``apu.BinSource`` interface: these bins in window ``window`` of ``frame``."""
        from .fpga_model import BinMeasurement
        f = np.asarray(bins_hz, dtype=float)
        return BinMeasurement(bin_hz=f, log_power=self.log_power(f, frame, window))


# ---------------------------------------------------------------------------
# plotting
# ---------------------------------------------------------------------------

def example_bins(model: SpectrumModel, n_bins: int = 24, n_coarse: int = 8,
                 delta_f: float = 0.25e6) -> np.ndarray:
    """A deployed-style layout: coarse spine + a bracket around each true edge."""
    lo, hi = model.true_edges()
    n_side = (n_bins - n_coarse) // 2
    span = 1.15 * max(hi - model.centre_hz, model.centre_hz - lo)
    return np.unique(np.concatenate([
        np.linspace(model.centre_hz - span, model.centre_hz + span, n_coarse),
        np.linspace(lo - delta_f, lo + delta_f, n_side),
        np.linspace(hi - delta_f, hi + delta_f, n_bins - n_coarse - n_side),
    ]))


def plot(model: SpectrumModel, *, seed: int = 0, n_windows: int = 4,
         n_bins: int = 24, f_span: float | None = None, n_hist: int = 4000):
    import matplotlib.pyplot as plt

    src = SyntheticSource(model, seed)
    lo, hi = model.true_edges()
    exp_edges = model.expected_edges()
    f_span = f_span or max(8.0 * model.sigma_hz, 1.5 * (hi - lo))
    # display grid at roughly the DFT resolution of a 256-point window
    f = np.arange(-f_span, f_span, model.fs / 256 / 2) + model.centre_hz
    db = lambda p: 10.0 * np.log10(np.maximum(p, 1e-300))
    MHZ = 1e6

    fig, ax = plt.subplots(1, 3, figsize=(18, 5.6))
    fig.suptitle(
        f"synthetic spectrum -- noise={model.noise}"
        f"{f' (sigma {model.sigma_db:.2f} dB)' if model.noise == 'gaussian_db' else ''}, "
        f"peak-to-floor {model.snr_db:g} dB (total SNR {model.total_snr_db:.1f} dB), "
        f"sigma {model.sigma_hz / MHZ:g} MHz, true -30 dB BW {model.bw_true / MHZ:.3f} MHz"
        f"{', quantised' if model.quantise else ''}", fontsize=11)

    def decorate(a, ylabel=True):
        a.axhline(-30, color="C3", ls=":", lw=1, label="-30 dB re signal peak")
        a.axhline(db(model.floor), color="0.5", ls="-.", lw=1, label="noise floor")
        for k, fe in enumerate((lo, hi)):
            a.axvline(fe / MHZ, color="C3", ls="--", lw=0.9,
                      label="true -30 dB edges" if k == 0 else None)
        if exp_edges is not None:
            for fe in exp_edges:
                a.axvline(fe / MHZ, color="C2", ls=":", lw=0.9)
        a.set_xlim(f[0] / MHZ, f[-1] / MHZ)
        a.set_ylim(min(-60, db(model.floor) - 15), 15)
        a.set_xlabel("baseband frequency [MHz]")
        if ylabel:
            a.set_ylabel("dB re signal peak")

    # (a) one window, dense view + sparse bins as the FPGA reports them
    a = ax[0]
    a.plot(f / MHZ, db(src.power(f, 0, 0)), lw=0.7, color="C0",
           label="window 0 (dense view)")
    a.plot(f / MHZ, db(model.expected(f)), "k", lw=1.5, label="expected = signal + floor")
    bins = example_bins(model, n_bins)
    u = src.log_power(bins, 0, 0)
    a.plot(bins / MHZ, u - model.level_units, "o", ms=5, mfc="none", color="C2",
           label=f"{len(bins)} sparse bins, FPGA units"
                 f"{' (3 dB steps)' if model.quantise else ''}")
    decorate(a)
    a.set_title("One window")
    a.legend(fontsize=7, loc="lower center")

    # (b) averaging over windows
    a = ax[1]
    pw = np.array([src.power(f, 0, w) for w in range(n_windows)])
    a.plot(f / MHZ, db(pw.mean(0)), lw=0.9, color="C1",
           label=f"linear mean of {n_windows} windows")
    a.plot(f / MHZ, db(pw.max(0)), lw=0.6, color="C4", alpha=0.7,
           label=f"max of {n_windows} windows")
    a.plot(f / MHZ, db(model.expected(f)), "k", lw=1.5, label="expected")
    decorate(a, ylabel=False)
    a.set_title("Averaging vs taking the max across windows\n"
                "(green dotted: where the expected spectrum crosses -30 dB re its own peak)",
                fontsize=10)
    a.legend(fontsize=7, loc="lower center")

    # (c) scatter statistics at the peak, in dB
    a = ax[2]
    if model.noise == "none":
        a.text(0.5, 0.5, "noise = none\n(no scatter)", ha="center", va="center",
               transform=a.transAxes, fontsize=12)
        a.set_axis_off()
    else:
        vals = np.array([src.power([model.centre_hz], 0, w)[0] for w in range(n_hist)])
        d = db(vals / model.expected(model.centre_hz))
        a.hist(d, bins=80, density=True, alpha=0.6,
               label=f"{n_hist} windows: mean {d.mean():+.2f} dB, std {d.std():.2f} dB")
        x = np.linspace(-30, 15, 600)
        lin = 10 ** (x / 10)
        a.plot(x, lin * np.exp(-lin) * np.log(10) / 10, "k", lw=1.3,
               label="exponential (in dB)")
        a.plot(x, np.exp(-0.5 * (x / model.sigma_db) ** 2) / (model.sigma_db * np.sqrt(2 * np.pi)),
               "C3--", lw=1.1, label=f"gaussian_db, sigma {model.sigma_db:.2f}")
        a.set(xlabel="bin power re expected [dB]", ylabel="pdf", xlim=(-30, 15),
              title="Per-bin scatter at the band centre")
        a.legend(fontsize=7, loc="upper left")

    fig.tight_layout()
    return fig


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Plot the synthetic frequency-domain model",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("--snr", type=float, default=40.0, help="peak-to-floor ratio [dB]")
    ap.add_argument("--noise", choices=("exponential", "gaussian_db", "none"),
                    default="exponential")
    ap.add_argument("--sigma-db", type=float, default=EXP_STD_DB,
                    help="spread of gaussian_db [dB]")
    ap.add_argument("--sigma", type=float, default=0.5, help="band sigma [MHz]")
    ap.add_argument("--centre", type=float, default=0.0, help="band centre [MHz]")
    ap.add_argument("--fs", type=float, default=31.25, help="sample rate [MHz]")
    ap.add_argument("--no-quantise", action="store_true", help="3*log2 instead of 3*floor(log2)")
    ap.add_argument("--windows", type=int, default=4, help="windows averaged in panel 2")
    ap.add_argument("--bins", type=int, default=24, help="sparse bins in the example layout")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--save", type=Path, default=None, help="write a PNG here instead of showing")
    a = ap.parse_args()

    model = SpectrumModel(fs=a.fs * 1e6, centre_hz=a.centre * 1e6, sigma_hz=a.sigma * 1e6,
                          snr_db=a.snr, noise=a.noise, sigma_db=a.sigma_db,
                          quantise=not a.no_quantise)
    lo, hi = model.true_edges()
    ee = model.expected_edges()
    print(f"true -30 dB edges   [{lo / 1e6:+.3f}, {hi / 1e6:+.3f}] MHz, BW {model.bw_true / 1e6:.3f} MHz")
    print(f"expected-spectrum   " + ("never reaches -30 dB re its peak (floor too high)" if ee is None
          else f"[{ee[0] / 1e6:+.3f}, {ee[1] / 1e6:+.3f}] MHz, BW {(ee[1] - ee[0]) / 1e6:.3f} MHz"))
    print(f"noise floor         {-a.snr:.1f} dB re peak (total-power SNR {model.total_snr_db:.1f} dB)")

    import matplotlib
    if a.save is not None:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig = plot(model, seed=a.seed, n_windows=a.windows, n_bins=a.bins)
    if a.save is not None:
        a.save.mkdir(parents=True, exist_ok=True)
        tag = f"{a.noise}_snr{a.snr:g}"
        out = a.save / f"synthetic_{tag}.png"
        fig.savefig(out, dpi=120)
        print(f"wrote {out}")
    else:
        plt.show()


if __name__ == "__main__":
    main()
