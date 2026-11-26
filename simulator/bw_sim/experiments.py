"""
First fragment of the grid: how the PEAK-mode slice should be chosen.

This settles a design question before the rest of the study is built, because
the answer changes what the FPGA reports.

The quantity being estimated is the **envelope** peak -- the maximum of the
transducer's underlying power spectrum. The per-window argmax is not that: it
is the maximum of one speckle realisation, which on exponential bin statistics
sits several units above the envelope and wanders with each realisation.

Two ways to spend the same M windows and the same N-bin interface:

``max-then-average``
    The FPGA reports a slice centred on *this window's* argmax. The APU
    averages what it receives. Variance falls by sqrt(M); the bias does not
    fall at all, because every sample already carries it.

``average-then-max``
    The FPGA reports a *fixed* slice -- the bins the APU placed. The APU
    averages those bins across windows and takes the maximum afterwards.
    Averaging first shrinks the per-bin spread, so the maximum lands closer to
    the envelope.

The bias matters more than the variance here: it is positive, so it raises the
threshold, pulls the crossings inward, under-estimates the bandwidth and
pushes the decimation factor toward aliasing. Variance averages out over
cycles; bias does not.

Data: real PICMUS lines at one depth (``picmus.py``). A group is the m_win
windows one PEAK phase would see -- successive transmit angles at that depth
(``mode="frames"``) or consecutive windows along one line (``mode="depth"``).
The envelope peak reference is the spectrum averaged over every window of every
group.

Run with::

    python -m bw_sim.experiments
    python -m bw_sim.experiments --dataset carotid_long --depth 1.5 --stride 2
"""

from __future__ import annotations

import numpy as np

from . import picmus
from .fpga_model import HardwareConfig, process_window

__all__ = ["peak_slice_comparison"]


def _to_linear(units) -> np.ndarray:
    """Undo 3*log2(.) back to a linear power."""
    return 2.0 ** (np.asarray(units, dtype=float) / 3.0)


def _to_units(linear) -> np.ndarray:
    return 3.0 * np.log2(np.maximum(np.asarray(linear, dtype=float), 1e-300))


def peak_slice_comparison(
    *,
    m_win: int = 4,
    n_groups: int = 600,
    n_bins: int = 24,
    cluster_sigma: float = 1.5,
    dataset: str = "contrast_speckle",
    depth_cm: float = 2.5,
    nperseg: int = 256,
    mode: picmus.FrameMode = "frames",
    angle_stride: int = 1,
    snr_db: float | None = None,
    seed: int = 101,
    verbose: bool = True,
) -> dict[str, dict[str, float]]:
    """Compare PEAK-slice strategies against the envelope peak.

    The per-window AGC is disabled so that levels are comparable across
    windows; with it enabled each window carries its own offset, which is
    harmless for a relative threshold but would confound this measurement.
    """
    cfg = HardwareConfig(agc_peak=None)
    data = picmus.load(dataset)
    ref = picmus.reference(data, data.sample_at(depth_cm),
                           picmus.cycle_span(mode, m_win, nperseg))
    centre, sigma = ref.centre, ref.sigma_equiv
    bins = np.linspace(centre - cluster_sigma * sigma,
                       centre + cluster_sigma * sigma, n_bins)

    rng = np.random.default_rng(seed)
    groups = [
        picmus.draw_cycle_data(data, ref, n_windows=m_win, nperseg=nperseg,
                               n_channels=1, rng=rng, mode=mode,
                               angle_stride=angle_stride, snr_db=snr_db)[0]
        for _ in range(n_groups)
    ]
    lp = np.array([[process_window(w, bins, data.fs, cfg).log_power for w in g]
                   for g in groups])                     # (n_groups, m_win, n_bins)

    # reference: the envelope peak, from the spectrum averaged over every window
    truth = float(_to_units(_to_linear(lp.reshape(-1, n_bins)).mean(axis=0).max()))

    def _slice(centre_idx: int, width: int) -> slice:
        start = max(0, min(centre_idx - width // 2, n_bins - width))
        return slice(start, start + width)

    out: dict[str, np.ndarray] = {}

    out["single-window argmax (M=1)"] = np.array([
        _to_units(_to_linear(lp[g, 0]).max()) for g in range(n_groups)
    ])

    for width in (3, 5):
        est = []
        for g in range(n_groups):
            per_window = [
                _to_linear(lp[g, m, _slice(int(np.argmax(lp[g, m])), width)]).max()
                for m in range(m_win)
            ]
            est.append(_to_units(np.mean(per_window)))
        out[f"argmax slice N={width}, max-then-avg"] = np.array(est)

    mid = n_bins // 2
    for width in (3, 5):
        sl = _slice(mid, width)
        out[f"fixed slice N={width}, avg-then-max"] = np.array([
            _to_units(_to_linear(lp[g, :, sl]).mean(axis=0).max())
            for g in range(n_groups)
        ])

    sl = _slice(mid, 5)
    out["fixed slice N=5, avg then top-2 mean"] = np.array([
        _to_units(np.sort(_to_linear(lp[g, :, sl]).mean(axis=0))[-2:].mean())
        for g in range(n_groups)
    ])

    stats = {}
    for name, est in out.items():
        err = est - truth
        stats[name] = {
            "bias": float(err.mean()),
            "std": float(err.std()),
            "rms": float(np.sqrt((err ** 2).mean())),
        }

    if verbose:
        print(f"\nPEAK-slice comparison  (M={m_win} windows, {n_groups} groups, "
              f"{n_bins} bins over +/-{cluster_sigma} sigma_eq "
              f"= +/-{cluster_sigma * sigma / 1e6:.2f} MHz)")
        print(f"data: {dataset}, {ref.depth_cm:.2f} cm, mode={mode}"
              f"{f' stride {angle_stride}' if mode == 'frames' else ''}, "
              f"data SNR >= {ref.snr_db:.0f} dB"
              f"{'' if snr_db is None else f', +AWGN {snr_db:g} dB'}")
        print(f"envelope-peak reference = {truth:.2f} units  "
              f"(1 unit = 3*log2, approx 1 dB)\n")
        width = max(len(k) for k in stats)
        print(f"{'strategy':<{width}} {'bias':>8} {'std':>8} {'RMS':>8}")
        print("-" * (width + 27))
        for name, s in stats.items():
            print(f"{name:<{width}} {s['bias']:+8.2f} {s['std']:8.2f} {s['rms']:8.2f}")
        print("\npositive bias raises the threshold -> narrower bandwidth "
              "-> more aggressive decimation -> aliasing")
    return stats


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="PEAK-slice comparison on PICMUS data")
    ap.add_argument("--dataset", default="contrast_speckle", choices=sorted(picmus.DATASETS))
    ap.add_argument("--depth", type=float, default=2.5)
    ap.add_argument("--mode", choices=("frames", "depth"), default="frames")
    ap.add_argument("--stride", type=int, default=1)
    ap.add_argument("--m-win", type=int, default=4)
    ap.add_argument("--groups", type=int, default=600)
    ap.add_argument("--snr", type=float, default=None)
    a = ap.parse_args()
    peak_slice_comparison(m_win=a.m_win, n_groups=a.groups, dataset=a.dataset,
                          depth_cm=a.depth, mode=a.mode, angle_stride=a.stride,
                          snr_db=a.snr)


if __name__ == "__main__":
    main()
