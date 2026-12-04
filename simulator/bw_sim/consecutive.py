"""
How much do the FFT band edges change from one acquisition to the next?

Supports the claim behind iterative refinement: the AFE runs acquisition N
with the decimation found in acquisition N-1, which is only valid if
consecutive acquisitions have nearly the same band. Measured here on the
reference alone (no sparse method): the frame-matched FFT estimate
(``fft_estimate(matched=True)``: peak from frame 1's windows, edges from
the averaged windows of frame 3) of every cycle of a dataset, compared
with the previous cycle's.

Acquisition N = one cycle, as in ``tracking``:

* PICMUS: transmits 3N..3N+2 of one element pair (75 transmits -> 25
  cycles, 24 consecutive pairs), every element pair of the probe (64 for
  m_ch = 2), at one depth. PICMUS has no time axis; consecutive transmit
  angles stand in for it.
* TinyProbe A-mode (``--amode name:start``): as PICMUS, shots 3N..3N+2 of
  one channel pair, every channel pair, 3 depth windows from ``start``.
* TinyProbe Doppler: Doppler frame N (~60 ms apart), all frames until the
  signal is gone (``--tp-tmax``).

Per consecutive pair (N-1, N), normalised by the previous bandwidth
BW_{N-1} (the quantity the decimation depends on; a baseband edge near 0 Hz
would make |df|/f meaningless, and an RF denominator would shrink the
numbers by the carrier):

    dl = |f_l,N - f_l,N-1| / BW_{N-1},  dr likewise,  dB = |BW_N - BW_{N-1}| / BW_{N-1}

plus how often D is unchanged and how often D_{N-1} > D_N (the previous
factor would alias acquisition N), and ``guard99``: the margin g on BW_{N-1}
that keeps D_{N-1} safe for acquisition N in 99 % of pairs (99th percentile
of BW_N / BW_{N-1} - 1; ``guard_frac`` in the APU). The FFT estimate itself is noisy, so the
change measured here is an upper bound on the change of the underlying band.

Run (from ``thesis/simulator``)::

    python -m bw_sim.consecutive
    python -m bw_sim.consecutive --picmus carotid_long:0.5 contrast_speckle:0.5 --no-tp
"""

from __future__ import annotations

import argparse

import numpy as np

from .apu import ApuConfig
from .fft_baseline import fft_estimate

MHZ = 1e6
DEFAULT_PICMUS = ("carotid_long:0.5", "carotid_cross:0.5", "contrast_speckle:0.5",
                  "resolution_distortion:1.0")


def picmus_series(cfg: ApuConfig, dataset: str, depth_cm: float) -> list[list[dict]]:
    """One series per element pair: the matched FFT estimate of every cycle."""
    from . import picmus, picmus_cycle as pc
    ref = pc._reference_for([cfg], dataset, depth_cm, cfg.nperseg)
    data = picmus.load(dataset)
    n_cyc = data.n_angles // 3
    out = []
    for c0 in range(0, data.n_elements - cfg.m_ch + 1, cfg.m_ch):
        series = []
        for j in range(n_cyc):
            src = pc.PicmusSystemSource(ref, 0, a0=3 * j, c0=c0,
                                        nperseg_fine=cfg.nperseg_fine)
            series.append(_row(fft_estimate(src, cfg, ref.fs, matched=True)))
        out.append(series)
    return out, data.f_demod, ref.fs


def amode_series(cfg_kw: dict, name: str, start: int):
    from . import tinyprobe as tp
    ref = tp.amode_reference(name, start)
    cfg = tp.amode_config(ref.fs, **cfg_kw)
    out = []
    for c0 in range(0, ref.iq.shape[1] - cfg.m_ch + 1, cfg.m_ch):
        out.append([_row(fft_estimate(tp.AModeSource(ref, a0, c0), cfg, ref.fs, matched=True))
                    for a0 in range(0, ref.iq.shape[0] - 2, 3)])
    return out, ref.f0, cfg


def tinyprobe_series(cfg: ApuConfig, *, start: int, t_max: float, name: str | None = None):
    from . import tinyprobe as tp
    name = name or tp.DEFAULT_ACQ
    ref = tp.reference(name, start, cfg.nperseg, cfg.m_ch)
    frames = [i for i in range(ref.iq.shape[0]) if ref.data.t[i] <= t_max]
    series = [_row(fft_estimate(tp.TinyProbeSource(ref, i, cfg), cfg, ref.fs, matched=True))
              for i in frames]
    return [series], ref.data.f0, ref.fs


def _row(est) -> dict:
    return dict(f_lo=est.f_lo, f_hi=est.f_hi, bw=est.bw, d=est.decimation, ok=not est.clipped)


def pair_stats(all_series: list[list[dict]]) -> dict:
    dl, dr, db, d_same, d_unsafe, bw, grow = [], [], [], [], [], [], []
    for s in all_series:
        for a, b in zip(s[:-1], s[1:]):
            if not (a["ok"] and b["ok"]):
                continue
            dl.append(abs(b["f_lo"] - a["f_lo"]) / a["bw"])
            dr.append(abs(b["f_hi"] - a["f_hi"]) / a["bw"])
            db.append(abs(b["bw"] - a["bw"]) / a["bw"])
            d_same.append(a["d"] == b["d"])
            d_unsafe.append(a["d"] > b["d"])
            grow.append(b["bw"] / a["bw"] - 1.0)
        bw += [r["bw"] for r in s if r["ok"]]
    dl, dr, db = (100 * np.array(x) for x in (dl, dr, db))
    return dict(n=len(db), bw=np.mean(bw) if bw else np.nan,
                dl=np.median(dl), dr=np.median(dr), db=np.median(db),
                db95=np.percentile(db, 95), dl_mean=np.mean(dl), dr_mean=np.mean(dr),
                db_mean=np.mean(db), d_same=100 * np.mean(d_same),
                d_unsafe=100 * np.mean(d_unsafe),
                # BW_{N-1} * (1 + g) >= BW_N makes D_{N-1} safe for acquisition N
                guard99=100 * max(0.0, np.percentile(grow, 99)))


HEADER = (f"{'data':<36} {'thr':>4} {'f_c':>6} {'BW':>5} {'pairs':>6} | "
          f"{'dl':>11} {'dr':>11} {'dBW':>11} {'dBW p95':>8} | {'D same':>6} {'D_N-1>D_N':>9} {'guard99':>7}")
SUB = (f"{'':<36} {'[dB]':>4} {'[MHz]':>6} {'[MHz]':>5} {'':>6} | "
       f"{'med (mean)':>11} {'med (mean)':>11} {'med (mean)':>11} {'[%]':>8} | {'[%]':>6} {'[%]':>9} {'[%]':>7}")


def fmt(label: str, drop: int, f_c: float, s: dict) -> str:
    return (f"{label:<36} {-drop:>4} {f_c / MHZ:>6.2f} {s['bw'] / MHZ:>5.2f} {s['n']:>6} | "
            f"{s['dl']:>4.1f} ({s['dl_mean']:>4.1f}) {s['dr']:>4.1f} ({s['dr_mean']:>4.1f}) "
            f"{s['db']:>4.1f} ({s['db_mean']:>4.1f}) {s['db95']:>8.1f} | "
            f"{s['d_same']:>6.0f} {s['d_unsafe']:>9.1f} {s['guard99']:>7.1f}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--picmus", nargs="*", default=list(DEFAULT_PICMUS),
                    help="dataset:depth_cm entries")
    ap.add_argument("--amode", nargs="*", default=["acquisition_20260423_161428:232",
                                                   "acquisition_20260423_123641:232"],
                    help="TinyProbe A-mode name:start entries")
    ap.add_argument("--no-tp", action="store_true", help="skip TinyProbe Doppler")
    ap.add_argument("--tp-start", type=int, default=100)
    ap.add_argument("--tp-drop", type=int, default=15)
    ap.add_argument("--tp-tmax", type=float, default=27.0,
                    help="last TinyProbe frame time [s] (signal gone after ~27 s)")
    a = ap.parse_args()

    print("consecutive acquisitions, frame-matched FFT reference; "
          "changes in % of BW_{N-1}")
    print(HEADER)
    print(SUB)
    if not a.no_tp:
        from . import tinyprobe as tp
        cfg = tp.default_config(threshold_drop=a.tp_drop)
        series, f_c, _ = tinyprobe_series(cfg, start=a.tp_start, t_max=a.tp_tmax)
        print(fmt("TinyProbe (Doppler frames)", cfg.threshold_drop, f_c, pair_stats(series)),
              flush=True)
    for item in a.amode:
        name, start = item.split(":")
        series, f_c, acfg = amode_series({}, name, int(start))
        print(fmt(f"TinyProbe A-mode {name.removeprefix('acquisition_')}",
                  acfg.threshold_drop, f_c, pair_stats(series)), flush=True)
    cfg = ApuConfig(m_ch=2)
    for item in a.picmus:
        name, depth = item.split(":")
        series, f_c, _ = picmus_series(cfg, name, float(depth))
        print(fmt(f"PICMUS {name} {float(depth):g} cm", cfg.threshold_drop, f_c,
                  pair_stats(series)), flush=True)


if __name__ == "__main__":
    main()
