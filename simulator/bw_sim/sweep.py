"""
Grid runner: paired Monte Carlo over the design space.

Data
----
Real PICMUS channel data (``picmus.py``), not the synthetic model. A "seed"
is a draw of lines -- a start angle and a start element -- at a fixed depth;
the truth is the spectrum of that depth span averaged over all 9600 lines.

Common random numbers
---------------------
The windows for a seed are drawn once and every configuration is run
against the same ones. Differences between configurations are then paired, so
realisation noise largely cancels and a few hundred seeds resolve what would
otherwise need thousands.

Metrics
-------
``bw_err_pct``   relative bandwidth error per EDGE phase -- the convergence plot
``aliased``      the chosen decimation violates Nyquist for the *true*
                 bandwidth. This is the safety metric: under-estimating the
                 bandwidth corrupts data irreversibly, over-estimating only
                 costs data rate, so a method with larger RMS error and zero
                 aliasing beats a tighter one that aliases 1 % of the time.
``dec_eff``      achieved decimation over the ideal decimation -- what the
                 guard margin is traded against.
``peak_err``     peak-level error in units. NOTE: the reference is the peak of
                 the m_win-averaged spectrum of the *same* windows, so this is
                 a per-cycle, relative figure -- good for ranking configs on
                 identical realisations, not an absolute bias. For the bias
                 against the true envelope peak, use
                 ``experiments.peak_slice_comparison``, which averages over
                 every window to build its reference.

Run with::

    python -m bw_sim.sweep                         # the centre-offset sweep
    python -m bw_sim.sweep --grid edge             # a staged grid
    python -m bw_sim.sweep --grid peak --dataset carotid_long --depth 1.5
    python -m bw_sim.sweep --mode depth            # consecutive windows on one line
"""

from __future__ import annotations

import argparse
import itertools
from dataclasses import asdict, dataclass, replace
from typing import Iterable, Sequence

import numpy as np

from . import picmus
from .apu import ApuConfig, max_decimation, run_cycle
from .fpga_model import HardwareConfig

__all__ = ["run_grid", "cycle_row", "summarise", "centre_offset_sweep", "staged_grid"]

MAX_CHANNELS = 8


@dataclass
class DataSpec:
    """Which real data a grid runs on."""

    dataset: str = "contrast_speckle"
    depth_cm: float = 2.5             # start of the analysed span
    nperseg: int = 256
    mode: picmus.FrameMode = "frames"
    angle_stride: int = 1             # frames mode: angles between successive frames
    snr_db: float | None = None       # extra white noise on top of the data's own

    def describe(self, ref: "picmus.Reference") -> str:
        return (f"{self.dataset}, {ref.depth_cm:.2f} cm, mode={self.mode}"
                f"{f' stride {self.angle_stride}' if self.mode == 'frames' else ''}, "
                f"N={self.nperseg}, true BW {ref.bw / 1e6:.3f} MHz "
                f"[{ref.f_lo / 1e6:+.2f}, {ref.f_hi / 1e6:+.2f}], "
                f"data SNR >= {ref.snr_db:.0f} dB"
                f"{'' if self.snr_db is None else f', +AWGN at {self.snr_db:g} dB'}")


def build_reference(spec: DataSpec, n_windows: int) -> tuple["picmus.PicmusData",
                                                              "picmus.Reference"]:
    data = picmus.load(spec.dataset)
    span = picmus.cycle_span(spec.mode, n_windows, spec.nperseg)
    ref = picmus.reference(data, data.sample_at(spec.depth_cm), span)
    return data, ref


def run_grid(
    configs: Sequence[ApuConfig],
    *,
    n_seeds: int = 200,
    spec: DataSpec | None = None,
    hw: HardwareConfig | None = None,
    seed0: int = 1000,
    verbose: bool = True,
) -> list[dict]:
    """Run every configuration against the same draws of real lines."""
    spec = spec or DataSpec()
    # fixed gain, not per-window AGC: the threshold crosses frame boundaries
    hw = hw or HardwareConfig(agc_peak=None)

    n_windows = max(c.windows_needed() for c in configs)
    n_channels = max(MAX_CHANNELS, max(c.m_ch for c in configs))

    data, ref = build_reference(spec, n_windows)
    scene = ref.scene()
    if verbose:
        print(f"[data] {spec.describe(ref)}")

    rows: list[dict] = []
    for s in range(n_seeds):
        windows = picmus.draw_cycle_data(
            data, ref, n_windows=n_windows, nperseg=spec.nperseg,
            n_channels=n_channels, rng=np.random.default_rng(seed0 + s),
            mode=spec.mode, angle_stride=spec.angle_stride, snr_db=spec.snr_db,
        )
        for ci, cfg in enumerate(configs):
            res = run_cycle(windows, scene, cfg, hw=hw)
            row = cycle_row(ci, s, cfg, res, scene.fs)
            rows.append(row)
    return rows


def cycle_row(config_id: int, seed: int, cfg: ApuConfig, res, fs: float) -> dict:
    """One flat record per (configuration, seed), the input to ``summarise``."""
    row = {"config_id": config_id, "seed": seed, **asdict(cfg),
           "overflowed": res.overflowed}
    if res.failed:
        row.update(failed=True, reason=res.reason, aliased=True)
        return row
    ideal = max_decimation(res.bw_true, fs)
    row.update(
        failed=False,
        reason="",
        aliased=res.aliased,
        peak_err=res.peak_units - res.peak_truth_units,
        decimation=res.decimation,
        dec_eff=res.decimation / ideal if ideal else np.nan,
        bw_true=res.bw_true,
    )
    for p, bw in enumerate(res.bw, start=1):
        row[f"bw_err_pct_p{p}"] = 100.0 * (bw - res.bw_true) / res.bw_true
    return row


def summarise(rows: Sequence[dict], by: Sequence[str]) -> "list[dict]":
    """Aggregate per configuration. Returns a pandas DataFrame when available."""
    keys = list(by)
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault(tuple(r[k] for k in keys), []).append(r)

    out = []
    for key, rs in sorted(groups.items(), key=lambda kv: str(kv[0])):
        ok = [r for r in rs if not r["failed"]]
        rec = dict(zip(keys, key))
        rec["n"] = len(rs)
        rec["fail_pct"] = 100.0 * (len(rs) - len(ok)) / len(rs)
        rec["alias_pct"] = 100.0 * np.mean([r["aliased"] for r in rs])
        rec["ovf_pct"] = 100.0 * np.mean([r["overflowed"] for r in rs])
        if ok:
            for p in (1, 2):
                col = f"bw_err_pct_p{p}"
                if col in ok[0]:
                    e = np.array([r[col] for r in ok])
                    rec[f"bias_p{p}"] = float(e.mean())
                    rec[f"rms_p{p}"] = float(np.sqrt((e ** 2).mean()))
            rec["peak_bias"] = float(np.mean([r["peak_err"] for r in ok]))
            rec["peak_rms"] = float(np.sqrt(np.mean([r["peak_err"] ** 2 for r in ok])))
            rec["dec_eff"] = float(np.mean([r["dec_eff"] for r in ok]))
        out.append(rec)

    try:
        import pandas as pd
        return pd.DataFrame(out)
    except ImportError:
        return out


def _show(df, cols: Sequence[str]) -> None:
    try:
        import pandas as pd
        with pd.option_context("display.width", 200, "display.max_columns", 50):
            print(df[list(cols)].to_string(index=False,
                                           float_format=lambda v: f"{v:8.2f}"))
    except Exception:
        for r in df:
            print({c: r.get(c) for c in cols})


# ---------------------------------------------------------------------------
# the centre-offset sweep
# ---------------------------------------------------------------------------

def centre_offset_sweep(n_seeds: int = 150, spec: DataSpec | None = None) -> None:
    """How far the PEAK cluster can be mis-centred before a fixed slice loses.

    The fixed slice beats the argmax-tracking slice on bias, but only while the
    cluster actually sits near the envelope peak. This finds the crossover --
    the practical question being whether that distance is larger than the
    centre error the system can realistically carry (the unknown depth-
    dependent downshift is ~0.2 MHz/cm, so ~1 MHz over a 5 cm range).
    """
    spec = spec or DataSpec()
    offsets = np.array([0.0, 0.25, 0.5, 0.75, 1.0, 1.5, 2.0]) * 1e6

    configs = [
        replace(ApuConfig(), peak_slice=sl, peak_estimator=est,
                centre_offset_hz=float(off), m_win=3, n_peak=5)
        for off in offsets
        for sl, est in (("fixed", "top2"), ("fixed", "argmax"), ("argmax", "argmax"))
    ]

    rows = run_grid(configs, n_seeds=n_seeds, spec=spec)
    _, ref = build_reference(spec, max(c.windows_needed() for c in configs))
    df = summarise(rows, ["centre_offset_hz", "peak_slice", "peak_estimator"])

    print(f"\nCentre-offset sweep  ({n_seeds} seeds, equivalent sigma = "
          f"{ref.sigma_equiv/1e6:.3f} MHz from the -6 dB width)")
    print("peak_bias/peak_rms are in log units (1 unit ~ 1 dB); "
          "positive bias -> aliasing direction\n")
    try:
        df = df.copy()
        df["offset_MHz"] = df["centre_offset_hz"] / 1e6
    except Exception:
        pass
    _show(df, ["offset_MHz", "peak_slice", "peak_estimator", "peak_bias",
               "peak_rms", "rms_p2", "alias_pct", "fail_pct", "ovf_pct"])


# ---------------------------------------------------------------------------
# staged grid
# ---------------------------------------------------------------------------

def staged_grid(stage: str = "edge", n_seeds: int = 150,
                spec: DataSpec | None = None) -> None:
    """Sweep one group of axes with the rest held at baseline.

    ``edge``    n_edge x edge_estimator -- independent of the peak problem, so
                settle it first and fix the winner
    ``peak``    m_win x n_peak x peak_estimator x peak_slice
    ``guard``   n_center x peak_update x guard_frac -- only worth running if
                the aliasing rate is not already zero
    ``channels`` m_ch at several added-noise levels -- coherent averaging only
                buys thermal noise, so this should do little on clean data and
                matter once noise is added
    """
    spec = spec or DataSpec()
    base = ApuConfig()
    if stage == "edge":
        configs = [replace(base, n_edge=n, edge_estimator=e)
                   for n, e in itertools.product((2, 3, 4, 5), ("loglinear", "lsq"))
                   if not (e == "lsq" and n < 3)]
        by = ["n_edge", "edge_estimator"]
    elif stage == "peak":
        configs = [replace(base, m_win=m, n_peak=n, peak_estimator=e, peak_slice=s)
                   for m, n, e, s in itertools.product(
                       (1, 2, 3, 4), (3, 5), ("argmax", "top2", "offset"),
                       ("fixed", "argmax"))]
        by = ["m_win", "n_peak", "peak_estimator", "peak_slice"]
    elif stage == "guard":
        configs = [replace(base, n_center=c, peak_update=u, guard_frac=g)
                   for c, u, g in itertools.product(
                       (0, 3, 4), ("none", "ema", "median"), (0.0, 0.02, 0.05))
                   if not (c == 0 and u != "none")]
        by = ["n_center", "peak_update", "guard_frac"]
    elif stage == "channels":
        configs = [replace(base, m_ch=m) for m in (1, 2, 4, 8)]
        by = ["m_ch"]
    else:
        raise SystemExit(f"unknown stage {stage!r}")

    if stage == "channels":
        for snr in (None, 30.0, 20.0, 10.0):
            rows = run_grid(configs, n_seeds=n_seeds, spec=replace(spec, snr_db=snr))
            df = summarise(rows, by)
            print(f"\n--- m_ch sweep, added noise: "
                  f"{'none' if snr is None else f'{snr:g} dB SNR'} ---")
            _show(df, by + ["peak_bias", "peak_rms", "rms_p2", "alias_pct"])
        return

    rows = run_grid(configs, n_seeds=n_seeds, spec=spec)
    df = summarise(rows, by)
    print(f"\n--- stage: {stage}  ({n_seeds} seeds, {len(configs)} configs) ---")
    _show(df, by + ["bias_p1", "rms_p1", "bias_p2", "rms_p2",
                    "peak_bias", "alias_pct", "fail_pct", "ovf_pct"])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--grid", choices=("edge", "peak", "guard", "channels"),
                    help="run a staged grid instead of the centre-offset sweep")
    ap.add_argument("--seeds", type=int, default=150)
    ap.add_argument("--dataset", default="contrast_speckle", choices=sorted(picmus.DATASETS))
    ap.add_argument("--depth", type=float, default=2.5, help="start depth [cm]")
    ap.add_argument("--nperseg", type=int, default=256)
    ap.add_argument("--mode", choices=("frames", "depth"), default="frames")
    ap.add_argument("--stride", type=int, default=1, help="angle stride between frames")
    ap.add_argument("--snr", type=float, default=None, help="add white noise at this SNR [dB]")
    args = ap.parse_args()
    spec = DataSpec(dataset=args.dataset, depth_cm=args.depth, nperseg=args.nperseg,
                    mode=args.mode, angle_stride=args.stride, snr_db=args.snr)
    if args.grid:
        staged_grid(args.grid, args.seeds, spec)
    else:
        centre_offset_sweep(args.seeds, spec)


if __name__ == "__main__":
    main()
