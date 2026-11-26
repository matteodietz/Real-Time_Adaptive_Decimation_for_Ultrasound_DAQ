"""
Adaptation: independent cycles on a spectrum that changes from cycle to cycle.

Every cycle starts from scratch with the same system-only priors (frame 1 at
0 Hz, frame 2 from the nominal band). Nothing is carried over between cycles,
so each row shows the method finding an unknown band on its own.

Two scenarios:

``drift``  synthetic: the Gaussian band's sigma and centre move linearly
           from a start to an end value over ``--cycles`` cycles, one new
           realisation per cycle. Reference: the analytic -30 dB band and the
           equal-data FFT (in this model sparse and FFT bins at different
           frequencies see independent scatter, so the frame-matched FFT is
           not a fair reference here).
``chain``  PICMUS: datasets back to back, e.g. contrast_speckle (~3.3 MHz)
           then carotid_long (~4.4 MHz). Each dataset contributes
           ``--cycles`` cycles on non-overlapping transmits (cycle k uses
           transmits 3k, 3k+1, 3k+2) of one fixed element pair. Reference:
           the frame-matched FFT (same windows as the sparse method). Each
           dataset is scaled to unit power at the depth (its own constant
           gain): the recordings have different raw scales, which a real
           system's fixed gain would not see. The switch between datasets is
           artificial, the spectra are real.

Figure: a timeline on top (estimated BW per cycle vs the references),
then one compact row (averaged panel of each frame) per cycle in ``--show``.

Run::

    python -m bw_sim.adapt drift                                   # 0.7 -> 0.3 MHz sigma
    python -m bw_sim.adapt drift --sigma 0.8 0.25 --centre 0 0.6 --cycles 40
    python -m bw_sim.adapt chain                                   # contrast -> carotid
    python -m bw_sim.adapt chain --chain contrast_speckle carotid_long resolution_distortion
    python -m bw_sim.adapt chain --show 0 10 20 --save plots
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Sequence

import numpy as np

from .apu import ApuConfig, max_decimation, run_cycle
from .fft_baseline import fft_estimate

MHZ = 1e6


# ---------------------------------------------------------------------------
# runs: one record per cycle
# ---------------------------------------------------------------------------

def run_drift(cfg: ApuConfig, *, cycles: int, sigma: Sequence[float],
              centre: Sequence[float], snr_db: float, seed0: int = 0) -> list[dict]:
    from .synthetic_signal import SpectrumModel, SyntheticSource
    out = []
    for k in range(cycles):
        t = k / max(cycles - 1, 1)
        model = SpectrumModel(sigma_hz=(sigma[0] + t * (sigma[-1] - sigma[0])) * MHZ,
                              centre_hz=(centre[0] + t * (centre[-1] - centre[0])) * MHZ,
                              snr_db=snr_db)
        src = SyntheticSource(model, seed=seed0 + k)
        res = run_cycle(src, model.scene(), cfg)
        fft = fft_estimate(src, cfg, model.fs)
        out.append(dict(cycle=k, label="", model=model, seed=seed0 + k, res=res,
                        bw=np.nan if res.failed else res.bw[-1], d=res.decimation,
                        bw_ref=fft.bw, d_ref=fft.decimation,
                        bw_true=model.bw_true, d_true=max_decimation(model.bw_true, model.fs),
                        fs=model.fs))
    return out


def run_chain(cfg: ApuConfig, *, chain: Sequence[str], cycles: int, depth_cm: float,
              element: int, nperseg: int = 256) -> list[dict]:
    from . import picmus_cycle as pc
    out = []
    for name in chain:
        ref = pc._reference_for([cfg], name, depth_cm, nperseg)
        n_tx = pc.picmus.load(name).n_angles
        n = min(cycles, n_tx // 3)
        for j in range(n):
            a0 = 3 * j
            src = pc.PicmusSystemSource(ref, 0, a0=a0, c0=element,
                                        nperseg_fine=cfg.nperseg_fine)
            res = run_cycle(src, ref.scene(), cfg)
            fft = fft_estimate(src, cfg, ref.fs, matched=True)
            out.append(dict(cycle=len(out), label=name, a0=a0, res=res,
                            bw=np.nan if res.failed else res.bw[-1], d=res.decimation,
                            bw_ref=fft.bw, d_ref=fft.decimation, fs=ref.fs))
    return out


# ---------------------------------------------------------------------------
# the figure
# ---------------------------------------------------------------------------

def _timeline(sub, recs: list[dict], ref_label: str, truth: bool, drop: int = 30) -> None:
    ax_bw = sub.subplots(1, 1)
    x = np.array([r["cycle"] for r in recs])
    ax_bw.plot(x, [r["bw_ref"] / MHZ for r in recs], "-", color="0.55", lw=2.5,
               label=ref_label)
    if truth:
        ax_bw.plot(x, [r["bw_true"] / MHZ for r in recs], "k--", lw=1.0, label="true band")
    ax_bw.plot(x, [r["bw"] / MHZ for r in recs], "o-", color="C3", ms=4, lw=1.0,
               label="sparse estimate")
    ax_bw.set_ylabel(f"-{drop} dB bandwidth [MHz]")
    # dataset segments (chain)
    labels = [r["label"] for r in recs]
    if any(labels):
        starts = [i for i, l in enumerate(labels) if i == 0 or l != labels[i - 1]]
        for s in starts[1:]:
            ax_bw.axvline(x[s] - 0.5, color="0.7", lw=1.0)
        for s, e in zip(starts, starts[1:] + [len(recs)]):
            ax_bw.text(0.5 * (x[s] + x[e - 1]), 1.01, labels[s], ha="center",
                       va="bottom", fontsize=9, transform=ax_bw.get_xaxis_transform())
    ax_bw.set_xlabel("cycle (each starts from scratch)")
    ax_bw.grid(alpha=0.3)


def _timeline_tinyprobe(sub, recs: list[dict], drop: int) -> None:
    """Over time: BW, and both edges in RF (baseband + f0)."""
    ax_bw, ax_e = sub.subplots(2, 1, sharex=True)
    t = np.array([r["t"] for r in recs])
    f0 = recs[0]["f0"]
    ax_bw.plot(t, [r["bw_ref"] / MHZ for r in recs], "-", color="0.55", lw=2.5,
               label="FFT, same rule and windows (frame-matched)")
    ax_bw.plot(t, [r["bw"] / MHZ for r in recs], "o-", color="C3", ms=3, lw=1.0,
               label="sparse estimate")
    ax_bw.set_ylabel(f"-{drop} dB bandwidth [MHz]")
    for key, ref_key in (("f_hi", "f_hi_ref"), ("f_lo", "f_lo_ref")):
        ax_e.plot(t, [(r[ref_key] + f0) / MHZ for r in recs], "-", color="0.55", lw=2.5)
        ax_e.plot(t, [(r[key] + f0) / MHZ for r in recs], "o-", color="C3", ms=3, lw=1.0)
    ax_e.set_ylabel(f"-{drop} dB edges, RF [MHz]")
    ax_e.set_xlabel("time [s] (each cycle starts from scratch)")
    for a in (ax_bw, ax_e):
        a.grid(alpha=0.3)
    # failed cycles (no crossing in frame 2): D = 1, marked on the time axis
    for r in recs:
        if r["res"].failed:
            for a in (ax_bw, ax_e):
                a.axvspan(r["t"] - 0.03, r["t"] + 0.03, color="0.85", lw=0)


def plot_adaptation(recs: list[dict], cfg: ApuConfig, show: Sequence[int], *,
                    kind: str, title: str, depth_cm: float = 0.5, element: int = 63):
    """Timeline + one compact row per cycle in ``show``."""
    import matplotlib.pyplot as plt
    from .synth_cycle import figure_legend, plot_cycle

    show = [k for k in show if 0 <= k < len(recs)]
    top = 1.5 if kind == "tinyprobe" else 0.95
    fig = plt.figure(figsize=(14.5, 2.5 + 4.2 * top + 4.3 * len(show)), layout="constrained")
    subs = np.atleast_1d(fig.subfigures(1 + len(show), 1,
                                        height_ratios=[top] + [1.0] * len(show)))
    if kind == "tinyprobe":
        _timeline_tinyprobe(subs[0], recs, cfg.threshold_drop)
    else:
        _timeline(subs[0], recs,
                  "FFT, same rule (equal data)" if kind == "drift"
                  else "FFT, same rule and windows (frame-matched)", truth=kind == "drift")
    # one x range for all synthetic rows, so the band visibly changes
    span = None
    if kind == "drift":
        span = max(1.6 * max(abs(e) for e in r["model"].true_edges()) for r in recs)
    for sub, k in zip(subs[1:], show):
        r = recs[k]
        if kind == "drift":
            m = r["model"]
            plot_cycle(m, cfg, r["seed"], compact=True, container=sub, legend=False,
                       title="", span_hz=span)
            head = (f"cycle {k}: sigma {m.sigma_hz / MHZ:.2f} MHz, centre "
                    f"{m.centre_hz / MHZ:+.2f} MHz, true BW {m.bw_true / MHZ:.2f} MHz")
        elif kind == "tinyprobe":
            from . import tinyprobe as tp
            tp.plot_cycle(cfg, r["frame"], compact=True, container=sub, legend=False,
                          title="")
            head = f"cycle {k}: Doppler frame {r['frame']}, t = {r['t']:.1f} s"
        else:
            from .picmus_cycle import plot_picmus_cycle
            plot_picmus_cycle(cfg, 0, dataset=r["label"], depth_cm=depth_cm, compact=True,
                              a0=r["a0"], c0=element, container=sub, legend=False, title="")
            head = f"cycle {k}: {r['label']}, transmits {r['a0'] + 1}-{r['a0'] + 3}"
        sub.suptitle(f"{head} -> estimated BW {r['bw'] / MHZ:.2f} MHz, D = {r['d']} "
                     f"(reference D = {r['d_ref']})", fontsize=11)
    figure_legend(fig)
    fig.suptitle(title, fontsize=12)
    return fig


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="kind", required=True)
    d = sp.add_parser("drift", help="synthetic band drifting over cycles")
    d.add_argument("--sigma", type=float, nargs=2, default=[0.7, 0.3], metavar=("START", "END"),
                   help="band sigma [MHz] at the first and last cycle")
    d.add_argument("--centre", type=float, nargs=2, default=[0.0, 0.0],
                   metavar=("START", "END"), help="band centre [MHz]")
    d.add_argument("--snr", type=float, default=40.0, help="peak-to-floor ratio [dB]")
    d.add_argument("--cycles", type=int, default=30)
    d.add_argument("--seed", type=int, default=0)
    c = sp.add_parser("chain", help="PICMUS datasets back to back")
    c.add_argument("--chain", nargs="+", default=["contrast_speckle", "carotid_long"])
    c.add_argument("--cycles", type=int, default=12, help="cycles per dataset (max 25)")
    c.add_argument("--depth", type=float, default=0.5, help="depth of window 0 [cm]")
    c.add_argument("--element", type=int, default=63, help="first element of the pair")
    tpp = sp.add_parser("tinyprobe", help="TinyProbe recording (beat phantom), one cycle "
                                           "per Doppler frame")
    tpp.add_argument("--acq", default=None, help="acquisition folder name (default: the "
                                                  "beat phantom, acquisition_20260827_174247)")
    tpp.add_argument("--every", type=int, default=1, help="use every n-th Doppler frame")
    tpp.add_argument("--start", type=int, default=120, help="first sample of the window")
    tpp.add_argument("--drop", type=int, default=20, help="threshold drop [dB]")
    tpp.add_argument("--peak-span", type=float, default=0.5, metavar="MHZ")
    for p in (d, c, tpp):
        dflt = 25 if p is tpp else None
        p.add_argument("--m-win", type=int, default=dflt or ApuConfig.m_win)
        p.add_argument("--m-win-edge", type=int, default=dflt or ApuConfig.m_win_edge)
        p.add_argument("--peak-k", type=int, default=ApuConfig.peak_k,
                       help="peak = mean of the k largest averaged bins (1 = plain max)")
        p.add_argument("--show", type=int, nargs="*", default=None,
                       help="cycles drawn as compact rows (default: first, middle, last "
                            "for drift; first of each dataset for chain)")
        p.add_argument("--save", type=Path, default=None)
    a = ap.parse_args()

    import matplotlib
    if a.save is not None:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    if a.kind == "tinyprobe":
        from . import tinyprobe as tp
        acq = a.acq or tp.DEFAULT_ACQ
        cfg = tp.default_config(m_win=a.m_win, m_win_edge=a.m_win_edge, peak_k=a.peak_k,
                                threshold_drop=a.drop, peak_half_span_hz=a.peak_span * MHZ)
        recs = tp.run(cfg, name=acq, every=a.every, start=a.start)
        if a.show is not None:
            show = a.show
        else:   # early, middle, late -- the nearest completed cycles (failed ones stop after frame 1)
            ok = [i for i, r in enumerate(recs) if not r["res"].failed]
            show = sorted({min(ok, key=lambda i: abs(i - q)) for q in
                           (len(recs) // 20, len(recs) // 2, len(recs) * 17 // 20)})
        title = (f"TinyProbe {acq} (Doppler block), -{a.drop} dB, m_win={a.m_win}, "
                 f"m_win_edge={a.m_win_edge}, peak span +/-{a.peak_span:g} MHz")
        fig = plot_adaptation(recs, cfg, show, kind="tinyprobe", title=title)
        name = f"adapt_tinyprobe_{acq}_drop{a.drop}_mw{a.m_win}_every{a.every}"
    elif a.kind == "drift":
        cfg = ApuConfig(m_win=a.m_win, m_win_edge=a.m_win_edge, peak_k=a.peak_k)
        recs = run_drift(cfg, cycles=a.cycles, sigma=a.sigma, centre=a.centre,
                         snr_db=a.snr, seed0=a.seed)
        show = a.show if a.show is not None else [0, a.cycles // 2, a.cycles - 1]
        title = (f"synthetic drift: sigma {a.sigma[0]:g} -> {a.sigma[1]:g} MHz, centre "
                 f"{a.centre[0]:+g} -> {a.centre[1]:+g} MHz, {a.snr:g} dB, "
                 f"m_win={a.m_win}, m_win_edge={a.m_win_edge}")
        fig = plot_adaptation(recs, cfg, show, kind="drift", title=title)
        name = (f"adapt_drift_s{a.sigma[0]:g}-{a.sigma[1]:g}_c{a.centre[0]:g}-{a.centre[1]:g}"
                f"_snr{a.snr:g}_n{a.cycles}")
    else:
        cfg = ApuConfig(m_ch=2, m_win=a.m_win, m_win_edge=a.m_win_edge, peak_k=a.peak_k)
        recs = run_chain(cfg, chain=a.chain, cycles=a.cycles, depth_cm=a.depth,
                         element=a.element)
        if a.show is not None:
            show = a.show
        else:
            labels = [r["label"] for r in recs]
            show = [i for i, l in enumerate(labels) if i == 0 or l != labels[i - 1]]
        title = (f"PICMUS datasets back to back @ {a.depth:g} cm, elements {a.element}.."
                 f"{a.element + 1}, m_win={a.m_win}, m_win_edge={a.m_win_edge}")
        fig = plot_adaptation(recs, cfg, show, kind="chain", title=title,
                              depth_cm=a.depth, element=a.element)
        name = f"adapt_chain_{'-'.join(a.chain)}_d{a.depth:g}_el{a.element}_n{a.cycles}"

    if a.peak_k != ApuConfig.peak_k:
        name += f"_k{a.peak_k}"

    for r in recs:
        if a.kind == "tinyprobe":
            continue
        print(f"cycle {r['cycle']:3d} {r['label']:18s} BW {r['bw'] / MHZ:6.3f} MHz D {r['d']:2d}"
              f" | reference {r['bw_ref'] / MHZ:6.3f} MHz D {r['d_ref']:2d}"
              + (f" | true {r['bw_true'] / MHZ:6.3f} MHz D {r['d_true']:2d}"
                 if "bw_true" in r else ""))
    if a.save is not None:
        a.save.mkdir(parents=True, exist_ok=True)
        out = a.save / f"{name}.png"
        fig.savefig(out, dpi=120)
        print(f"wrote {out}")
    else:
        plt.show()


if __name__ == "__main__":
    main()
