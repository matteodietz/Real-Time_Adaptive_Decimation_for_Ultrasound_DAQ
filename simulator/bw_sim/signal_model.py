"""
Synthetic ultrasound signal model for the bandwidth-estimator study.

Everything here is **complex baseband** (post-demodulation, post-decimation),
i.e. the same domain the FPGA's sparse DFT operates in.


Spectrum model
--------------
The pulse-echo *power* spectrum of the transducer is Gaussian::

    P(f) = exp( -(f - f_c)^2 / (2 * sigma_f^2) )

which gives analytic ground truth for any -X dB bandwidth::

    f_edge = f_c +/- sqrt(2 * ln(10^(X/10))) * sigma_f

Frequency-dependent attenuation exp(-a*f) applied to a Gaussian yields another
Gaussian of the *same* width whose centre is shifted down by ``a * sigma_f^2``.
That is the standard depth-dependent downshift, and it is what makes the
tracking problem real rather than hypothetical.

An asymmetric spectrum (which breaks the symmetry assumptions baked into the
peak estimators) is available by giving the transducer more than one lobe.


Speckle
-------
A fully developed speckle A-line is a complex Gaussian process with the
transducer PSD, obtained by filtering complex white noise. Consequently each
periodogram bin is exponentially distributed (chi-squared, 2 DOF): its standard
deviation equals its mean, ~5.6 dB of swing per bin per window. That single
statistical fact is what makes a single-bin ``argmax`` an unreliable peak
estimate, so ``validate.py`` checks it explicitly before anything else is
trusted.


Channels
--------
Element *i* carries a speckle component correlated with its neighbours plus an
independent thermal-noise component::

    x_i = sqrt(rho) * s_shared + sqrt(1 - rho) * s_i + n_i

rho = 1 is the pessimistic limit (elements see identical speckle), rho = 0 the
optimistic one. Coherent (pre-detection) averaging of M elements reduces
thermal noise but **cannot** reduce speckle variance for any rho: a sum of
jointly Gaussian processes is still Gaussian, so the per-bin statistics stay
chi-squared with 2 DOF. Only incoherent (power-domain) averaging changes that.
The harness measures both effects rather than assuming either.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

__all__ = [
    "half_width_factor",
    "HALF_WIDTH_6DB",
    "HALF_WIDTH_30DB",
    "Lobe",
    "Transducer",
    "ChannelModel",
    "generate_windows",
]


def half_width_factor(drop_db: float) -> float:
    """Half width of a Gaussian *power* spectrum at -drop_db, in units of sigma."""
    return float(np.sqrt(2.0 * np.log(10.0 ** (drop_db / 10.0))))


HALF_WIDTH_6DB = half_width_factor(6.0)    # 1.66255
HALF_WIDTH_30DB = half_width_factor(30.0)  # 3.71692


@dataclass(frozen=True)
class Lobe:
    """One Gaussian lobe of the power spectrum.

    ``offset`` is relative to the transducer centre frequency, ``sigma_scale``
    relative to the transducer sigma. A single Lobe(1.0, 0.0, 1.0) is the
    symmetric default; adding a weaker, offset lobe produces the skewed
    spectrum used as the robustness case.
    """

    weight: float = 1.0
    offset: float = 0.0        # [Hz], relative to f_c
    sigma_scale: float = 1.0


@dataclass(frozen=True)
class Transducer:
    """Transducer + propagation model.

    Defaults loosely match the PICMUS L11-4v acquisitions (5.2 MHz centre,
    125 MHz ADC decimated by 4).
    """

    f0: float = 5.2e6              # RF centre frequency [Hz]
    fbw_6db: float = 0.6           # -6 dB fractional bandwidth of the power spectrum
    f_demod: float = 5.2e6         # demodulation frequency [Hz]
    fs: float = 31.25e6            # baseband sample rate [Hz]
    alpha_db_mhz_cm: float = 0.5   # one-way amplitude attenuation [dB/(MHz*cm)]
    c: float = 1540.0              # speed of sound [m/s]
    lobes: tuple[Lobe, ...] = field(default=(Lobe(),))

    # -- geometry -----------------------------------------------------------
    @property
    def sigma_f(self) -> float:
        """Sigma of the Gaussian power spectrum [Hz]."""
        return self.fbw_6db * self.f0 / (2.0 * HALF_WIDTH_6DB)

    @property
    def is_symmetric(self) -> bool:
        return len(self.lobes) == 1 and self.lobes[0].offset == 0.0

    def attenuation_coeff(self, depth_cm: float) -> float:
        """``a`` in the two-way power factor exp(-a*f), units 1/Hz.

        One-way amplitude loss is ``alpha * f_MHz * z_cm`` dB, so the two-way
        power ratio is 10^(-alpha*f_MHz*z/5).
        """
        return (np.log(10.0) / 5.0) * self.alpha_db_mhz_cm * depth_cm / 1e6

    def depth_cm(self, sample_index: int) -> float:
        """Depth of a sample index along the A-line [cm] (two-way travel)."""
        return 0.5 * self.c * (sample_index / self.fs) * 100.0

    # -- spectrum -----------------------------------------------------------
    def baseband_lobes(self, depth_cm: float) -> list[tuple[float, float, float]]:
        """Lobes as (weight, centre_baseband_Hz, sigma_Hz) at a given depth."""
        a = self.attenuation_coeff(depth_cm)
        out = []
        for lobe in self.lobes:
            sigma = self.sigma_f * lobe.sigma_scale
            centre_rf = self.f0 + lobe.offset - a * sigma ** 2
            out.append((lobe.weight, centre_rf - self.f_demod, sigma))
        return out

    def power_spectrum(self, f: np.ndarray, depth_cm: float = 0.0) -> np.ndarray:
        """Normalised (peak = 1) baseband power spectrum at the given depth."""
        f = np.asarray(f, dtype=float)
        p = np.zeros_like(f)
        for weight, centre, sigma in self.baseband_lobes(depth_cm):
            p += weight * np.exp(-((f - centre) ** 2) / (2.0 * sigma ** 2))
        return p / p.max()

    def true_edges(self, depth_cm: float = 0.0, drop_db: float = 30.0,
                   n_grid: int = 200_001) -> tuple[float, float]:
        """Ground-truth -drop_db edges of the baseband power spectrum [Hz].

        Analytic for a single lobe; a fine grid search with linear
        interpolation otherwise (still exact to well below any error the
        estimator under test can produce).
        """
        if self.is_symmetric:
            weight, centre, sigma = self.baseband_lobes(depth_cm)[0]
            hw = half_width_factor(drop_db) * sigma
            return centre - hw, centre + hw

        span = 8.0 * self.sigma_f
        _, centre0, _ = self.baseband_lobes(depth_cm)[0]
        f = np.linspace(centre0 - span, centre0 + span, n_grid)
        db = 10.0 * np.log10(self.power_spectrum(f, depth_cm) + 1e-300)
        target = -drop_db
        above = db >= target
        if not above.any():
            raise ValueError("spectrum never reaches the peak; check parameters")
        i0, i1 = np.argmax(above), len(above) - 1 - np.argmax(above[::-1])

        def _cross(ia: int, ib: int) -> float:
            da, db_ = db[ia] - target, db[ib] - target
            if da == db_:
                return float(f[ia])
            t = da / (da - db_)
            return float(f[ia] + t * (f[ib] - f[ia]))

        return _cross(i0 - 1, i0), _cross(i1 + 1, i1)


@dataclass(frozen=True)
class ChannelModel:
    """Inter-element correlation and thermal noise.

    ``rho`` is the speckle correlation between any two elements; ``snr_db`` is
    the per-element total signal power over total thermal-noise power.
    """

    rho: float = 0.9
    snr_db: float = 30.0


def _filtered_noise(n: int, fs: float, lobes, rng: np.random.Generator) -> np.ndarray:
    """Complex Gaussian process of length ``n`` with the given power spectrum.

    Generated longer than needed and cropped from the middle, so the circular
    convolution implied by the FFT does not show up at the edges. Normalised by
    the *expected* power, not the realised power, so the natural per-realisation
    fluctuation is preserved (normalising by the realised power would quietly
    condition away part of the speckle statistics this model exists to study).
    """
    n_gen = int(2 ** np.ceil(np.log2(max(4 * n, 1024))))
    w = (rng.standard_normal(n_gen) + 1j * rng.standard_normal(n_gen)) / np.sqrt(2.0)

    f = np.fft.fftfreq(n_gen, d=1.0 / fs)
    power = np.zeros_like(f)
    for weight, centre, sigma in lobes:
        power += weight * np.exp(-((f - centre) ** 2) / (2.0 * sigma ** 2))
    amp = np.sqrt(power)

    x = np.fft.ifft(np.fft.fft(w) * amp)
    scale = np.sqrt(np.mean(amp ** 2))
    x = x / scale

    start = (n_gen - n) // 2
    return x[start:start + n]


def generate_windows(
    transducer: Transducer,
    channels: ChannelModel,
    *,
    n_channels: int = 1,
    n_windows: int = 1,
    nperseg: int = 256,
    depth_cm: float = 3.0,
    rng: np.random.Generator,
) -> np.ndarray:
    """Generate consecutive analysis windows for several elements.

    Returns an array of shape ``(n_channels, n_windows, nperseg)`` of complex
    baseband samples, unit mean power per element before thermal noise.

    Consecutive windows are cut from one continuous realisation, so they are
    distinct speckle realisations in the same sense the real A-line gives you:
    the correlation length of the process is ~fs/(2*sigma_f) samples, far
    shorter than one window, so non-overlapping windows are effectively
    independent looks at the same underlying spectrum.
    """
    if not 0.0 <= channels.rho <= 1.0:
        raise ValueError("rho must lie in [0, 1]")

    n_total = n_windows * nperseg
    lobes = transducer.baseband_lobes(depth_cm)

    shared = _filtered_noise(n_total, transducer.fs, lobes, rng)

    noise_power = 10.0 ** (-channels.snr_db / 10.0)
    out = np.empty((n_channels, n_total), dtype=complex)
    for ch in range(n_channels):
        indep = _filtered_noise(n_total, transducer.fs, lobes, rng)
        speckle = np.sqrt(channels.rho) * shared + np.sqrt(1.0 - channels.rho) * indep
        thermal = np.sqrt(noise_power / 2.0) * (
            rng.standard_normal(n_total) + 1j * rng.standard_normal(n_total)
        )
        out[ch] = speckle + thermal

    return out.reshape(n_channels, n_windows, nperseg)
