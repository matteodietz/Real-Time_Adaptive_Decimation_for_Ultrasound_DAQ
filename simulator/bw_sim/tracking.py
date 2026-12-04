"""
Bandwidth tracking over a series of acquisitions, on two platforms.

The figure for the results subsection on iterative refinement. It shows
two things:

1. **Different transducers.** TinyProbe (f0 = 2.25 MHz) and PICMUS / L11-4v
   (demodulated at 5.208 MHz) have different centre frequencies and
   bandwidths; the same algorithm tracks both with only system-level priors.
2. **One acquisition's estimate is valid for the next.** The decimation
   factor found in cycle k-1 is what the AFE applies to the acquisition of
   cycle k. That only works if consecutive acquisitions have nearly the
   same spectrum. The printout compares the lag-0 error (estimate k vs
   reference k) with the lag-1 error (estimate k-1 vs reference k) and
   counts the cycles where the applied factor would have been too large
   (D_{k-1} > D_ref,k, i.e. aliasing). The dataset-wide statistic of how much
   the reference edges move between consecutive acquisitions is in
   ``consecutive``.

Time series:

* TinyProbe, A-mode (default, ``--tp-mode amode``): handled exactly like
  PICMUS -- cycle k = shots 3k, 3k+1, 3k+2 of one channel pair, windows =
  consecutive 256-sample depth segments from ``--tp-start``, -30 dB,
  3 windows per frame. Default recording acquisition_20260423_161428
  (30 MHz, 16 channels, 1000 samples, 0.75 ms shot period; echoes from
  sample ~290 with ~35-40 dB peak-to-floor). No timestamps are stored.
  RF high-pass at 0.5 MHz (``tinyprobe.AMODE_HP_HZ``) against a ~0.25 MHz
  interference line.
* TinyProbe, Doppler (``--tp-mode doppler``): consecutive Doppler frames (one
  cycle per frame, ~60 ms apart, 25 shots per algorithm frame), -15 dB
  (peak-to-floor only ~20-23 dB on that recording), window from sample 100;
  see ``tinyprobe.py``.
* PICMUS: one dataset has no time axis, so successive transmit angles stand
  in for it: cycle k uses transmits 3k, 3k+1, 3k+2 of one element pair
  (as ``adapt chain``). -30 dB threshold, 3 windows per frame.

Reference ("FFT"): the frame-matched FFT estimate of the same cycle -- the
same rule on the full 256-point grid, peak from frame 1's windows, edges from
the averaged windows of frame 3, i.e. exactly the data the sparse method's
final edges come from.

Figure: top, both -x dB band edges per cycle in baseband (0 Hz = each
platform's demodulation frequency); below, one cycle of each platform frame by frame (frames 1, 2, 3,
averaged panels), as in ``adapt``.

Run (from ``thesis/simulator``)::

    python -m bw_sim.tracking
    python -m bw_sim.tracking --tp-mode doppler --save plots
    python -m bw_sim.tracking --show 10 --save plots
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from .apu import ApuConfig, max_decimation
from .adapt import run_chain

MHZ = 1e6
C_TP, C_PM = "C0", "C3"          # one colour per platform throughout the figure
AMODE_ACQ = "acquisition_20260423_161428"


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------

def run_tinyprobe_doppler(cfg: ApuConfig, *, first: int, n_cycles: int, every: int,
                  start: int, acq: str) -> list[dict]:
    from . import tinyprobe as tp
    recs = tp.run(cfg, name=acq, every=every, start=start, first=first, n_cycles=n_cycles)
    for r in recs:
        r["f_c"] = r["f0"]
    return recs


def run_picmus(cfg: ApuConfig, *, dataset: str, n_cycles: int, depth_cm: float,
               element: int) -> list[dict]:
    from . import picmus
    recs = run_chain(cfg, chain=[dataset], cycles=n_cycles, depth_cm=depth_cm, element=element)
    f_c = picmus.load(dataset).f_demod
    for r in recs:
        res = r["res"]
        r["f_lo"] = np.nan if res.failed else res.f_left[-1]
        r["f_hi"] = np.nan if res.failed else res.f_right[-1]
        r["f_c"] = f_c
    _add_fft_edges(recs, cfg, dataset, depth_cm, element)
    return recs


def _add_fft_edges(recs: list[dict], cfg: ApuConfig, dataset: str, depth_cm: float,
                   element: int) -> None:
    """``run_chain`` keeps only the FFT bandwidth; recompute its edges (cheap)."""
    from . import picmus_cycle as pc
    from .fft_baseline import fft_estimate
    ref = pc._reference_for([cfg], dataset, depth_cm, cfg.nperseg)
    for r in recs:
        src = pc.PicmusSystemSource(ref, 0, a0=r["a0"], c0=element,
                                    nperseg_fine=cfg.nperseg_fine)
        fft = fft_estimate(src, cfg, ref.fs, matched=True)
        r["f_lo_ref"], r["f_hi_ref"] = fft.f_lo, fft.f_hi


def lag_stats(recs: list[dict]) -> dict:
    """Lag-0 vs lag-1 agreement with the per-cycle FFT reference.

    lag 0: estimate of cycle k vs reference of cycle k (the method itself);
    lag 1: estimate of cycle k-1 vs reference of cycle k (what the AFE runs
    with on acquisition k). ``unsafe``: D_{k-1} > D_ref,k (would alias)."""
    bw = np.array([r["bw"] for r in recs])
    ref = np.array([r["bw_ref"] for r in recs])
    fs = recs[0]["fs"]
    e0 = (bw - ref) / ref
    e1 = (bw[:-1] - ref[1:]) / ref[1:]
    d_prev = np.array([max_decimation(b, fs) for b in bw[:-1]])
    d_ref = np.array([r["d_ref"] for r in recs[1:]])
    ok0, ok1 = np.isfinite(e0), np.isfinite(e1)
    return dict(
        n=len(recs), failed=int((~np.isfinite(bw)).sum()),
        mape0=100 * np.median(np.abs(e0[ok0])), bias0=100 * np.mean(e0[ok0]),
        mape1=100 * np.median(np.abs(e1[ok1])), bias1=100 * np.mean(e1[ok1]),
        d_eq1=100 * np.mean(d_prev[ok1] == d_ref[ok1]),
        unsafe1=int((d_prev[ok1] > d_ref[ok1]).sum()), n1=int(ok1.sum()),
        ref_cv=100 * np.std(ref) / np.mean(ref))


# ---------------------------------------------------------------------------
# figure
# ---------------------------------------------------------------------------

# per platform: tracking colour; in the cycle rows the full FFT is drawn like
# the tracking reference line, the true edges darker dashed, the estimated
# edges in the platform colour
# darker shades for the sparse estimates / estimated edges, the base colour
# (semi-transparent, thick) for the FFT reference / full FFT
C_TP_EST, C_PM_EST = "#0f4c81", "#a11d1d"
REF_ALPHA, REF_LW = 0.55, 4.0
STYLE_TP = dict(fft_color=C_TP, fft_alpha=REF_ALPHA, fft_lw=REF_LW, true_color="#08306b",
                est_color=C_TP_EST)
STYLE_PM = dict(fft_color=C_PM, fft_alpha=REF_ALPHA, fft_lw=REF_LW, true_color="#67000d",
                est_color=C_PM_EST)
C_SHOW, SHOW_ALPHA = "C4", 0.3   # the cycle drawn below: band, box behind its rows, connectors
SPAN_HZ = 3.25e6                  # x range of the cycle rows, both platforms (ticks -3..3)


def _edges(ax, recs, color, est_color):
    """Both band edges in baseband: FFT reference as thick translucent lines,
    sparse estimate as dots (left edge) and triangles (right edge)."""
    x = np.arange(len(recs))
    for k, rk, mk in (("f_lo", "f_lo_ref", "o"), ("f_hi", "f_hi_ref", "^")):
        ax.plot(x, np.array([r[rk] for r in recs]) / MHZ, "-", color=color,
                alpha=REF_ALPHA, lw=REF_LW)
        ax.plot(x, np.array([r[k] for r in recs]) / MHZ, mk, color=est_color, ms=6)


def _tracking_legend(ax, font):
    """One line: the platforms by colour, the line/marker kinds in grey."""
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    h = [Patch(color=C_TP, label="TinyProbe"), Patch(color=C_PM, label="PICMUS"),
         Line2D([], [], color="0.4", alpha=REF_ALPHA, lw=REF_LW, label="FFT reference"),
         Line2D([], [], color="0.25", marker="o", ls="", ms=6, label="sparse, left edge"),
         Line2D([], [], color="0.25", marker="^", ls="", ms=6, label="sparse, right edge")]
    ax.legend(handles=h, fontsize=font - 1, loc="lower center", bbox_to_anchor=(0.5, 1.01),
              ncol=len(h), frameon=False, handlelength=1.6, columnspacing=1.6)


def _legend_proxy(h):
    """A grey copy of a line handle (colour differs per platform)."""
    from matplotlib.lines import Line2D
    return Line2D([], [], color="0.35", ls=h.get_linestyle(), lw=h.get_linewidth(),
                  alpha=h.get_alpha(), marker=h.get_marker(), ms=h.get_markersize(),
                  mfc=h.get_markerfacecolor() if h.get_marker() not in ("", "None") else None)


def plot_tracking(tp_recs, pm_recs, tp_cfg, pm_cfg, *, show: int, dataset: str,
                  depth_cm: float, element: int, tp_row, description: str):
    """``tp_row(container, rec, style)`` draws the TinyProbe cycle row.
    ``description``: text block below the legend (to be cropped for the paper
    and moved into the caption)."""
    import matplotlib.pyplot as plt
    from .picmus_cycle import plot_picmus_cycle
    from .synth_cycle import COMPACT_FONT as FONT

    import textwrap
    description = "\n".join(textwrap.fill(line, 150, subsequent_indent="  ")
                            for line in description.split("\n"))
    n_desc = description.count("\n") + 1
    from matplotlib.colors import to_rgba
    fig = plt.figure(figsize=(14.5, 9.6 + 0.22 * n_desc), layout="constrained")
    top, _gap, cycles, bottom = fig.subfigures(
        4, 1, height_ratios=[0.85, 0.07, 1.55, 0.13 + 0.04 * n_desc])
    # one box behind both cycle rows, in the colour of the cycle band; the
    # axes keep their white background
    cycles.set_facecolor(to_rgba(C_SHOW, SHOW_ALPHA))
    # right spacer column: a little purple margin right of the cycle panels
    cells = cycles.subfigures(2, 2, width_ratios=[1.0, 0.03])
    row_tp, row_pm = cells[0, 0], cells[1, 0]
    for sf in cells.flat:
        sf.set_facecolor("none")
    ax = top.subplots(1, 1)

    _edges(ax, tp_recs, C_TP, C_TP_EST)
    _edges(ax, pm_recs, C_PM, C_PM_EST)
    ax.axhline(0.0, color="0.5", lw=0.8, ls=":")
    ax.set_ylim(-3.0, 3.0)
    ax.set_ylabel("BW edges, baseband [MHz]", fontsize=FONT)
    ax.set_xlabel("cycle", fontsize=FONT, loc="right")
    ax.tick_params(labelsize=FONT)
    ax.grid(alpha=0.3)
    for recs, c in ((tp_recs, C_TP), (pm_recs, C_PM)):
        for i, r in enumerate(recs):
            if r["res"].failed:
                ax.axvspan(i - 0.4, i + 0.4, color=c, alpha=0.08, lw=0)
    ax.axvline(show, color=C_SHOW, lw=6, alpha=SHOW_ALPHA, zorder=0)
    _tracking_legend(ax, FONT)

    r = tp_recs[show]
    tp_row(row_tp, r, STYLE_TP)
    row_tp.suptitle("TinyProbe", fontsize=FONT + 4)
    r = pm_recs[show]
    plot_picmus_cycle(pm_cfg, 0, dataset=dataset, depth_cm=depth_cm, compact=True,
                      a0=r["a0"], c0=element, container=row_pm, legend=False, title="",
                      style=STYLE_PM, span_hz=SPAN_HZ)
    row_pm.suptitle("PICMUS", fontsize=FONT + 4)
    for a_ in row_tp.get_axes() + row_pm.get_axes():
        a_.set_xticks(np.arange(-int(SPAN_HZ // MHZ), int(SPAN_HZ // MHZ) + 1))
        a_.set_yticks(np.arange(-60, 1, 20))
    for row in (row_tp, row_pm):     # short label: the panels are too low for the long one
        row.get_axes()[0].set_ylabel("power [dB]", fontsize=FONT)


    # one legend for the cycle rows (grey where the colour is per platform),
    # then the description
    handles: dict[str, object] = {}
    for a_ in row_tp.get_axes() + row_pm.get_axes():  # noqa: E501
        for hh, ll in zip(*a_.get_legend_handles_labels()):
            handles.setdefault(ll, hh)
    for ll in ("full FFT", "true edges", "estimated edges"):
        if ll in handles:
            handles[ll] = _legend_proxy(handles[ll])
    bottom.legend(handles.values(), handles.keys(), loc="upper center", ncol=len(handles),
                  fontsize=FONT - 0.5, frameon=False, handlelength=1.3, handletextpad=0.3,
                  columnspacing=0.9, bbox_to_anchor=(0.5, 1.0))
    bottom.text(0.01, 0.0, description, ha="left", va="bottom", fontsize=10,
                family="monospace", transform=bottom.transSubfigure)
    _zoom_funnel(fig, ax, cycles, show)
    return fig


def _zoom_funnel(fig, ax, box, x, apex_axes_y: float = -0.11, band_pt: float = 6.0):
    """Fill from the cycle band down to the box behind the cycle rows: the band
    continues below the axis (past the tick labels) to ``apex_axes_y`` (axes
    fraction), then widens to the box's top corners. Figure-level patches are
    not part of the constrained layout, so the layout is computed once and
    then frozen."""
    from matplotlib.colors import to_rgba
    from matplotlib.lines import Line2D
    from matplotlib.patches import Polygon
    from matplotlib.transforms import blended_transform_factory
    fig.canvas.draw()
    fig.set_layout_engine("none")
    to_fig = fig.transFigure.inverted()
    xy = blended_transform_factory(ax.transData, ax.transAxes)
    (xc, y0), (_, ya) = to_fig.transform(xy.transform([(x, 0.0), (x, apex_axes_y)]))
    hw = 0.5 * band_pt / 72.0 / fig.get_figwidth()          # half the band width
    (bx0, by1), (bx1, _) = to_fig.transform(
        [(box.bbox.x0, box.bbox.y1), (box.bbox.x1, box.bbox.y1)])
    pts = [(xc - hw, y0), (xc + hw, y0), (xc + hw, ya), (bx1, by1), (bx0, by1), (xc - hw, ya)]
    fig.add_artist(Polygon(pts, closed=True, transform=fig.transFigure,
                           facecolor=to_rgba(C_SHOW, SHOW_ALPHA), edgecolor="none"))
    for (xa, xb) in ((xc - hw, bx0), (xc + hw, bx1)):
        fig.add_artist(Line2D([xa, xb], [ya, by1], transform=fig.transFigure,
                              color=C_SHOW, alpha=0.6, lw=1.2))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print(name: str, recs: list[dict]) -> None:
    s = lag_stats(recs)
    print(f"{name}: {s['n']} cycles, {s['failed']} failed; reference BW varies by "
          f"{s['ref_cv']:.1f} % (std/mean) across cycles")
    print(f"  lag 0 (estimate k   vs FFT k): median |err| {s['mape0']:5.2f} %, "
          f"bias {s['bias0']:+5.2f} %")
    print(f"  lag 1 (estimate k-1 vs FFT k): median |err| {s['mape1']:5.2f} %, "
          f"bias {s['bias1']:+5.2f} %; D_(k-1) = D_ref,k in {s['d_eq1']:.0f} %, "
          f"D_(k-1) > D_ref,k (would alias) in {s['unsafe1']}/{s['n1']} cycles")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cycles", type=int, default=25,
                    help="cycles per platform (PICMUS has at most 25: 75 transmits / 3)")
    ap.add_argument("--dataset", default="carotid_long", help="PICMUS dataset")
    ap.add_argument("--depth", type=float, default=0.5, help="PICMUS depth of window 0 [cm]")
    ap.add_argument("--element", type=int, default=63, help="PICMUS first element of the pair")
    ap.add_argument("--tp-mode", choices=("amode", "doppler"), default="amode")
    ap.add_argument("--acq", default=None, help="TinyProbe acquisition (default per mode: "
                    f"amode {AMODE_ACQ}, doppler the beat phantom)")
    ap.add_argument("--tp-start", type=int, default=None,
                    help="first sample of window 0 (default: amode 232, doppler 100)")
    ap.add_argument("--tp-drop", type=int, default=None,
                    help="TinyProbe threshold [dB below peak] (default: amode 30, doppler 15)")
    ap.add_argument("--tp-element", type=int, default=0, help="amode: first channel of the pair")
    ap.add_argument("--tp-first", type=int, default=0,
                    help="first shot (amode) / Doppler frame (doppler)")
    ap.add_argument("--tp-every", type=int, default=1, help="doppler: every n-th frame")
    ap.add_argument("--show", type=int, default=None,
                    help="cycle drawn below, both platforms (default: middle)")
    ap.add_argument("--save", type=Path, default=None)
    a = ap.parse_args()

    import matplotlib
    if a.save is not None:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from . import tinyprobe as tp

    amode = a.tp_mode == "amode"
    acq = a.acq or (AMODE_ACQ if amode else tp.DEFAULT_ACQ)
    start = a.tp_start if a.tp_start is not None else (232 if amode else 100)
    drop = a.tp_drop if a.tp_drop is not None else (30 if amode else 15)
    if amode:
        ref = tp.amode_reference(acq, start)
        tp_cfg = tp.amode_config(ref.fs, threshold_drop=drop)
        tp_recs = tp.run_amode(tp_cfg, name=acq, start=start, element=a.tp_element,
                               first=a.tp_first, n_cycles=a.cycles)
        tp_axis = "shots 3k..3k+2"

        def tp_row(container, r, style):
            tp.plot_amode_cycle(tp_cfg, r["a0"], name=acq, start=start, element=a.tp_element,
                                compact=True, container=container, legend=False, title="",
                                style=style, span_hz=SPAN_HZ)
        tp_desc = (f"TinyProbe A-mode {acq}, window 0 from sample {start} (fs "
                   f"{ref.fs / MHZ:g} MHz, RF high-pass {tp.AMODE_HP_HZ / MHZ:g} MHz), "
                   f"-{tp_cfg.threshold_drop} dB, m_win = {tp_cfg.m_win}, "
                   f"m_win_edge = {tp_cfg.m_win_edge}; cycle k = shots 3k..3k+2, "
                   f"channels {a.tp_element}-{a.tp_element + 1}")

        def tp_cycle(r):
            return f"shots {r['a0']}-{r['a0'] + 2}, channels {a.tp_element}-{a.tp_element + 1}"
    else:
        tp_cfg = tp.default_config(threshold_drop=drop)
        tp_recs = run_tinyprobe_doppler(tp_cfg, first=a.tp_first, n_cycles=a.cycles,
                                        every=a.tp_every, start=start, acq=acq)
        tp_axis = "consecutive Doppler frames"

        def tp_row(container, r, style):
            tp.plot_cycle(tp_cfg, r["frame"], name=acq, start=start, compact=True,
                          container=container, legend=False, title="", style=style,
                          span_hz=SPAN_HZ)
        tp_desc = (f"TinyProbe Doppler {acq}, window from sample {start}, "
                   f"-{tp_cfg.threshold_drop} dB, m_win = m_win_edge = {tp_cfg.m_win}; "
                   f"cycle k = Doppler frame k")

        def tp_cycle(r):
            return f"Doppler frame {r['frame']}, t = {r['t']:.2f} s"
    pm_cfg = ApuConfig(m_ch=2)
    pm_recs = run_picmus(pm_cfg, dataset=a.dataset, n_cycles=a.cycles, depth_cm=a.depth,
                         element=a.element)
    _print(f"TinyProbe {a.tp_mode}", tp_recs)
    _print(f"PICMUS {a.dataset}", pm_recs)

    def pick(recs, k):
        if k is not None:
            return k
        ok = [i for i, r in enumerate(recs) if not r["res"].failed]
        return min(ok, key=lambda i: abs(i - len(recs) // 2))

    show = a.show if a.show is not None else pick(tp_recs, None)
    s_tp, s_pm = lag_stats(tp_recs), lag_stats(pm_recs)
    rt, rp = tp_recs[show], pm_recs[show]
    description = "\n".join([
        "Bandwidth tracking over consecutive acquisitions.",
        tp_desc + ".",
        f"PICMUS {a.dataset} at {a.depth:g} cm, -{pm_cfg.threshold_drop} dB, "
        f"m_win = {pm_cfg.m_win}, m_win_edge = {pm_cfg.m_win_edge}; cycle k = transmits "
        f"3k..3k+2, elements {a.element}-{a.element + 1}.",
        "Tracking: FFT reference = frame-matched FFT on the same windows (peak from frame 1, "
        "edges from frame 3). Median |BW error| vs FFT: "
        f"TinyProbe {s_tp['mape0']:.1f} %, PICMUS {s_pm['mape0']:.1f} %.",
        f"Rows: cycle {show}. TinyProbe {tp_cycle(rt)}, baseband re {rt['f_c'] / MHZ:g} MHz "
        f"-> BW {rt['bw'] / MHZ:.2f} MHz (FFT {rt['bw_ref'] / MHZ:.2f}). "
        f"PICMUS transmits {rp['a0'] + 1}-{rp['a0'] + 3}, baseband re {rp['f_c'] / MHZ:g} MHz "
        f"-> BW {rp['bw'] / MHZ:.2f} MHz (FFT {rp['bw_ref'] / MHZ:.2f}).",
    ])
    fig = plot_tracking(tp_recs, pm_recs, tp_cfg, pm_cfg, show=show, dataset=a.dataset,
                        depth_cm=a.depth, element=a.element, tp_row=tp_row,
                        description=description)
    if a.save is not None:
        a.save.mkdir(parents=True, exist_ok=True)
        out = a.save / (f"tracking_{a.tp_mode}_{acq.removeprefix('acquisition_')}"
                        f"_s{start}-{drop}dB_{a.dataset}_d{a.depth:g}"
                        f"_el{a.element}_n{a.cycles}.png")
        fig.savefig(out, dpi=150)
        print(f"wrote {out}")
    else:
        plt.show()


if __name__ == "__main__":
    main()
