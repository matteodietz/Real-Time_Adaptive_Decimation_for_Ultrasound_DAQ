"""
Run the three-phase cycle (``apu.run_cycle``) on the synthetic frequency model.

A cycle is three frames: frame 1 (PEAK, ``m_win`` windows on the same bins),
frames 2 and 3 (EDGE coarse / fine, ``m_win_edge`` windows each). See ``apu``.
One seed = one ``SyntheticSource``: the scatter of each window is fixed by
(seed, frame, window), so every configuration sees the same realisation -- the comparisons
are paired, exactly as in ``sweep.py``. The rows have the same format as
``sweep.run_grid``'s, so ``sweep.summarise`` aggregates them.

Run::

    python -m bw_sim.synth_cycle                        # summary vs the FFT baseline
    python -m bw_sim.synth_cycle --snr 35 --seeds 1000 --compare
    python -m bw_sim.synth_cycle --plot                 # one cycle, frame by frame
    python -m bw_sim.synth_cycle --plot --prior-err -0.5 --offset 0.3
    python -m bw_sim.synth_cycle --plot --seed 3 --save plots
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from dataclasses import dataclass
from typing import Callable, Sequence

import numpy as np

from .apu import ApuConfig, CycleResult, run_cycle
from .fft_baseline import add_fft_columns, compare, fft_estimate
from .sweep import _show, cycle_row, summarise
from .synthetic_signal import EXP_STD_DB, SpectrumModel, SyntheticSource

__all__ = ["run_synthetic", "plot_cycle", "PlotView", "plot_cycle_view"]


def run_synthetic(configs: Sequence[ApuConfig], model: SpectrumModel, *,
                  n_seeds: int = 500, seed0: int = 0) -> list[dict]:
    """Every configuration against the same ``n_seeds`` synthetic realisations."""
    scene = model.scene()
    rows: list[dict] = []
    for s in range(n_seeds):
        src = SyntheticSource(model, seed=seed0 + s)
        ffts: dict[tuple, object] = {}
        for ci, cfg in enumerate(configs):
            res = run_cycle(src, scene, cfg)
            row = cycle_row(ci, s, cfg, res, scene.fs)
            # the FFT baseline on the same windows, same peak rule and drop
            key = (cfg.m_win, cfg.m_win_edge, cfg.nperseg, cfg.peak_estimator,
                   cfg.peak_k, cfg.threshold_drop, cfg.guard_frac)
            if key not in ffts:
                ffts[key] = (fft_estimate(src, cfg, scene.fs),
                             fft_estimate(src, cfg, scene.fs, matched=True))
            row.update(compare(res, ffts[key][0], scene.fs, bw_true=scene.bw_true))
            row.update(compare(res, ffts[key][1], scene.fs, bw_true=scene.bw_true,
                               suffix="_m"))
            rows.append(row)
    return rows


@dataclass
class PlotView:
    """What ``plot_cycle_view`` needs from a data source, apart from the cycle.

    Linear powers are relative to the true signal peak (= 1); ``level_units``
    is that peak in the FPGA's log units, so reported bin values map onto the
    same axis (units - level_units ~ dB re peak).
    """

    f: np.ndarray                                  # dense frequency grid [Hz]
    expected: np.ndarray                           # expected spectrum on f, linear
    dense: Callable[[int, int], np.ndarray]        # (frame, window) -> linear on f
    level_units: float
    edges: tuple[float, float]                     # true -30 dB edges [Hz]
    y_floor: float                                 # lower y limit [dB]
    title: str                                     # data description for the title
    fs: float
    # centring of the FPGA's 3*floor(log2) values: they sit on average this many
    # units below the true power (1.5 for floor, 0 unquantised). Every
    # FPGA-derived value (bins, peak, threshold) is drawn shifted up by it, so
    # it shares the axis with the dense curves.
    quant_offset: float = 0.0


QUANT_CENTRE_UNITS = 1.5   # mean of 3*(log2 x - floor(log2 x)), uniform fraction


COMPACT_FONT = 13         # text size of the compact (paper) figures


def figure_legend(fig, one_line: bool = False) -> None:
    """One legend for a whole figure, centred below everything, one entry per
    label (taken from every axes, subfigures included)."""
    handles: dict[str, object] = {}
    for a in fig.get_axes():
        for h, l in zip(*a.get_legend_handles_labels()):
            handles.setdefault(l, h)
    if one_line:    # spread over the full figure width
        fig.legend(handles.values(), handles.keys(), loc="outside lower center",
                   ncol=len(handles), mode="expand", fontsize=COMPACT_FONT - 0.5, frameon=False,
                   handlelength=1.1, handletextpad=0.3, columnspacing=0.6, borderaxespad=0.2)
    else:
        fig.legend(handles.values(), handles.keys(), loc="outside lower center",
                   ncol=min(len(handles), 6), fontsize=10, frameon=False)


def plot_cycle(model: SpectrumModel, cfg: ApuConfig = ApuConfig(), seed: int = 0,
               compact: bool = False, container=None, legend: bool = True,
               title: str | None = None, span_hz: float | None = None):
    """One cycle on the synthetic model; see ``plot_cycle_view``."""
    scene = model.scene()
    src = SyntheticSource(model, seed)
    trace: list[dict] = []
    res: CycleResult = run_cycle(src, scene, cfg, debug_trace=trace)
    lo, hi = model.true_edges()
    if span_hz is None:     # x range around 0 Hz (the demodulation frequency)
        span_hz = 1.6 * max(abs(hi), abs(lo))
    f = np.linspace(-span_hz, span_hz, 3000)
    view = PlotView(f=f, expected=model.expected(f),
                    dense=lambda fr, w: src.power(f, fr, w),
                    level_units=model.level_units, edges=(lo, hi),
                    y_floor=min(-50, -model.snr_db - 10),
                    title=f"noise={model.noise}, peak-to-floor {model.snr_db:g} dB",
                    fs=model.fs, quant_offset=QUANT_CENTRE_UNITS if model.quantise else 0.0)
    return plot_cycle_view(view, cfg, res, trace, seed, compact=compact,
                           container=container, legend=legend, title=title), res


def plot_cycle_view(view: PlotView, cfg: ApuConfig, res: CycleResult, trace: list[dict],
                    seed: int, *, compact: bool = False, container=None,
                    legend: bool = True, title: str | None = None,
                    style: dict | None = None):
    """One cycle, frame by frame.

    ``compact``: one row, only the averaged panel of each frame (frame 1:
    peak and threshold, frames 2 and 3: the edges). ``container``: draw into
    this figure or subfigure (e.g. one row of a stacked sequence) instead of a
    new figure; ``legend=False`` leaves the legend to the caller
    (``figure_legend``); ``title`` replaces the default title. ``style``
    overrides the colours of the averaged panels (e.g. one colour per platform
    in ``tracking``): keys ``fft_color``, ``fft_alpha``, ``fft_lw`` (full-FFT
    curve), ``true_color`` (true edges, dashed), ``est_color`` (estimated edges).

    Top row, frame 1 (PEAK): one panel per window -- the window's dense
    spectrum and the 24 sparse bins as the FPGA reports them -- and a last
    panel with everything averaged over the windows (linear domain, as the
    APU does), the max of the averaged sparse bins, the peak estimate and the
    threshold derived from it.
    Rows 2 and 3, frames 2 and 3 (EDGE coarse / fine): the same layout -- one
    panel per window when m_win_edge > 1, then the average (a single panel
    when m_win_edge = 1). Default (``edge_slice="all"``): every window reports
    all bins; the last panel shows the dense mean of the frame's windows, the
    bins averaged per bin (black) and their outermost threshold crossings (the
    estimated edges). With the RTL comparison rule (``"crossing"``) the
    per-window bracketing pairs (circles) and crossings (x) are drawn instead.

    Everything is in log units re the true signal peak (1 unit ~ 1 dB).
    Returns the figure.
    """
    import matplotlib.pyplot as plt

    MHZ = 1e6
    f = view.f
    lo, hi = view.edges
    u = lambda p: 3.0 * np.log2(np.maximum(p, 1e-300))           # linear -> units re peak
    rel = lambda x: np.asarray(x, dtype=float) - view.level_units + view.quant_offset
    lin = lambda x: 2.0 ** (np.asarray(x, dtype=float) / 3.0)

    n_top = cfg.m_win + 1
    n_edge_cols = cfg.m_win_edge + 1 if cfg.m_win_edge > 1 else 1
    n_cols = max(n_top, n_edge_cols, 2)
    peak_tr = [t for t in trace if t["phase"].startswith("PEAK")]
    edge_tr = [t for t in trace if not t["phase"].startswith("PEAK")]
    n_rows = len(peak_tr) + len(edge_tr)
    if compact:
        fig = container or plt.figure(figsize=(4.8 * n_rows, 4.6), layout="constrained")
        axs = list(np.atleast_1d(fig.subplots(1, n_rows)))
        # None = a per-window panel that the compact view leaves out
        peak_rows = [[None] * len(t["log_power"]) + [axs[i]] for i, t in enumerate(peak_tr)]
        edge_rows = [[None] * len(t["log_power"]) + [axs[len(peak_tr) + i]]
                     for i, t in enumerate(edge_tr)]
    else:
        fig = container or plt.figure(figsize=(4.6 * n_cols, 4.7 * n_rows),
                                      layout="constrained")
        rows = fig.subfigures(n_rows, 1)
        peak_rows = [list(np.atleast_1d(rows[r].subplots(1, n_top)))
                     for r in range(len(peak_tr))]
        edge_rows = [list(np.atleast_1d(rows[r].subplots(1, n_edge_cols)))
                     for r in range(len(peak_tr), n_rows)]
    ylabel = "normalized power [dB]"
    font = COMPACT_FONT if compact else 10
    st = dict(fft_color="C0", fft_alpha=0.8, fft_lw=1.4, true_color="C3", est_color="C3")
    st.update(style or {})

    def edge_text(left, right, mark):
        return (rf"$f_l^{{{mark}}} = {left / MHZ:.2f}$, "
                rf"$f_r^{{{mark}}} = {right / MHZ:.2f}$")   # MHz, as the x axis

    def frame_axes(a, bins, title, averaged=False):
        # the frame's bin frequencies as short ticks on the x axis; the true
        # edges only in frame 1's averaged panel (frames 2-3 see other data,
        # so a truth line there would compare different spectra)
        a.plot(np.asarray(bins) / MHZ, np.zeros(len(bins)), "|", ms=9, mew=1.2,
               color="k", transform=a.get_xaxis_transform(), clip_on=False,
               label="bin frequencies")
        if averaged:
            for j, fe in enumerate((lo, hi)):
                a.axvline(fe / MHZ, color=st["true_color"], ls="--",
                          lw=0.9 if style is None else 1.6,
                          label="true edges" if j == 0 else None)
        a.set_ylim(view.y_floor, 12)
        a.set_xlim(f[0] / MHZ, f[-1] / MHZ)
        a.set_xlabel("baseband frequency [MHz]", fontsize=font)
        a.tick_params(labelsize=font)
        a.set_title(title, fontsize=font)

    def threshold_line(a, thr, off=0):
        # off: the frame's window-length offset (frame 3 with nperseg_fine);
        # bins and threshold are drawn shifted back onto the frame-1 scale
        a.axhline(rel(thr) - off, color="C2", lw=1.6, label="estimated threshold")

    def window_panel(a, k, w, bins, values, title, off=0):
        a.plot(f / MHZ, u(view.dense(k, w)), color="C0", lw=0.9, alpha=0.8,
               label="full FFT")
        frame_axes(a, bins, title)
        a.plot(bins / MHZ, rel(values) - off, "o", ms=4, mfc="none", color="k",
               label="sparse bins, one window")

    def mean_curve(a, k, n_w):
        a.plot(f / MHZ, u(np.mean([view.dense(k, w) for w in range(n_w)], axis=0)),
               color=st["fft_color"], lw=st["fft_lw"], alpha=st["fft_alpha"],
               label="full FFT")

    # ---------------- frame 1: PEAK -----------------------------------------
    for top, t0 in zip(peak_rows, peak_tr):
        fr = t0["frame"]
        name = "frame 1 (PEAK)"
        bins = t0["bin_hz"]
        rep_idx = list(t0["reported"][0])
        if not compact:
            for k, lp in enumerate(t0["log_power"]):
                window_panel(top[k], fr, k, bins, lp, f"{name}, window {k + 1}/{cfg.m_win}")
        next(a for a in top if a is not None).set_ylabel(ylabel, fontsize=font)

        a = top[-1]
        mean_curve(a, fr, cfg.m_win)
        frame_axes(a, bins, f"{name}: " + (edge_text(lo, hi, "t") if compact else
                                           f"averaged over {cfg.m_win} windows"),
                   averaged=True)
        avg = 3.0 * np.log2(np.mean([lin(lp) for lp in t0["log_power"]], axis=0))
        a.plot(bins / MHZ, rel(avg), "o", ms=5, color="k", label="sparse bins, averaged")
        if cfg.peak_slice == "all":
            k = cfg.peak_k if cfg.peak_estimator == "topk" else \
                {"argmax": 1, "top2": 2, "top3": 3}.get(cfg.peak_estimator, 1)
            sel, lab = list(np.argsort(avg)[-k:]), f"top {k} bins" if k > 1 else "top bin"
        else:
            sel, lab = rep_idx, f"reported slice ({cfg.n_peak} bins)"
        a.plot(bins[sel] / MHZ, rel(avg[sel]), "o", ms=9, mfc="none", mew=1.5,
               color="C4", label=lab)
        a.axhline(rel(t0["peak_units"]), color="C4", lw=1.0, ls="--", label="peak estimate")
        if t0 is peak_tr[-1]:
            threshold_line(a, res.abs_threshold)

    # ---------------- frames 2, 3: EDGE ----------------------------------
    def draw_reports(a, t, w, color):
        """RTL comparison rule only: the pair(s) the FPGA reported in window w
        and the per-window crossing."""
        bins = t["bin_hz"]
        off = t.get("units_offset", 0)
        for r in t["reports"][w]:
            if r is not None:
                a.plot(bins[list(r.bin_idx)] / MHZ, rel(r.log_pwr) - off, "o", ms=9,
                       mfc="none", color=color, mew=1.5, label="reported pairs")
        for fc in t["crossings"][w]:
            if fc is not None:
                a.plot([fc / MHZ], [rel(t["threshold"]) - off], "x", ms=10, mew=2,
                       color=color, label="per-window crossings")

    win_colors = ["C4", "C8", "C9", "C5", "C6", "C7"]

    for axes, t in zip(edge_rows, edge_tr):
        k = t["frame"]
        bins = t["bin_hz"]
        n_w = len(t["log_power"])
        off = t.get("units_offset", 0)
        name = f"frame {k + 1} ({t['phase']})"
        if t.get("nperseg"):
            name += f", N={t['nperseg']}" + (f" (thr +{off} u)" if off else "")

        # the individual windows (only when there is more than one)
        if n_w > 1 and not compact:
            for w in range(n_w):
                window_panel(axes[w], k, w, bins, t["log_power"][w],
                             f"{name}, window {w + 1}/{n_w}", off)
                if cfg.edge_slice == "crossing":
                    threshold_line(axes[w], t["threshold"], off)
                    draw_reports(axes[w], t, w, win_colors[w % len(win_colors)])

        # the combination -- what the APU concludes from the frame
        a = axes[-1]
        bw = t["f_right"] - t["f_left"]
        mean_curve(a, k, n_w)
        if compact:
            head = (f"frame {k + 1} ({t['phase']}): "
                    + edge_text(t["f_left"], t["f_right"], r"\ast"))
        else:
            head = name if n_w == 1 else f"{name}: averaged over {n_w} windows"
            head += f"\nBW {bw / MHZ:.3f} MHz"
        frame_axes(a, bins, head)
        if t.get("averaged") is not None:
            a.plot(bins / MHZ, rel(t["averaged"]) - off, "o", ms=5, color="k",
                   label="sparse bins, averaged")
        else:   # RTL comparison rule
            if n_w == 1:
                a.plot(bins / MHZ, rel(t["log_power"][0]) - off, "o", ms=4, mfc="none",
                       color="k", label="sparse bins, one window")
            for w in range(n_w):
                draw_reports(a, t, w, win_colors[w % len(win_colors)])
        threshold_line(a, t["threshold"], off)
        for j, fe in enumerate((t["f_left"], t["f_right"])):
            a.axvline(fe / MHZ, color=st["est_color"], lw=1.6,
                      label="estimated edges" if j == 0 else None)
        if not compact:
            axes[0].set_ylabel(ylabel, fontsize=font)

    if legend:
        figure_legend(fig, one_line=compact)
    if title is None:
        title = (
            f"one cycle, seed {seed} -- {view.title}\n"
            f"m_win={cfg.m_win}, m_win_edge={cfg.m_win_edge}, frame 1: "
            + (f"all {cfg.n_bins} bins over +/-{cfg.peak_half_span_hz / MHZ:g} MHz, "
               if cfg.peak_slice == "all" else f"n_peak={cfg.n_peak} ({cfg.peak_slice}), ")
            + f"peak {cfg.peak_estimator}{cfg.peak_k if cfg.peak_estimator == 'topk' else ''}, "
            f"bw_nom {cfg.bw_nominal_hz / MHZ:g} MHz, "
            + ("frames 2-3: all bins, averaged, then crossed" if cfg.edge_slice == "all"
               else f"edge_slice={cfg.edge_slice}, n_edge={cfg.n_edge}"
               + (f", edge_combine={cfg.edge_combine}" if cfg.edge_slice == "crossing"
                  else "")))
    fig.suptitle(title, fontsize=11)
    return fig


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_argument_group("signal model")
    g.add_argument("--snr", type=float, default=40.0, help="peak-to-floor ratio [dB]")
    g.add_argument("--noise", choices=("exponential", "gaussian_db", "none"),
                   default="exponential")
    g.add_argument("--sigma-db", type=float, default=EXP_STD_DB)
    g.add_argument("--sigma", type=float, default=0.5, help="band sigma [MHz]")
    g.add_argument("--no-quantise", action="store_true")
    g = ap.add_argument_group("method")
    g.add_argument("--m-win", type=int, default=ApuConfig.m_win,
                   help="windows in frame 1 (PEAK)")
    g.add_argument("--m-win-edge", type=int, default=ApuConfig.m_win_edge,
                   help="windows in frames 2 and 3 (EDGE); the summary runs 1..3")
    g.add_argument("--peak-k", type=int, default=ApuConfig.peak_k,
                   help="peak = mean of the k largest averaged bins")
    g.add_argument("--peak-span", type=float, default=ApuConfig.peak_half_span_hz / 1e6,
                   metavar="MHZ", help="frame-1 bins over 0 +/- this [MHz]")
    g.add_argument("--bw-nom", type=float, default=ApuConfig.bw_nominal_hz / 1e6,
                   metavar="MHZ", help="nominal band for frame 2's starting edges [MHz]")
    g = ap.add_argument_group("robustness: extra prior error")
    g.add_argument("--offset", type=float, default=0.0, metavar="MHZ",
                   help="centre error [MHz]")
    g.add_argument("--prior-err", type=float, nargs="+", default=[0.0], metavar="MHZ",
                   help="frame-2 starting-edge error [MHz], + = outward; one value or "
                        "LEFT RIGHT")
    g = ap.add_argument_group("run")
    g.add_argument("--seeds", type=int, default=500)
    g.add_argument("--compare", action="store_true",
                   help="summary: add the RTL per-window crossing rule as a comparison")
    g.add_argument("--plot", action="store_true", help="plot one cycle instead")
    g.add_argument("--compact", action="store_true",
                   help="--plot: one row, only the averaged panel of each frame")
    g.add_argument("--seed", type=int, default=0, help="seed for --plot")
    g.add_argument("--save", type=Path, default=None)
    a = ap.parse_args()

    model = SpectrumModel(sigma_hz=a.sigma * 1e6, snr_db=a.snr, noise=a.noise,
                          sigma_db=a.sigma_db, quantise=not a.no_quantise)
    cfg = ApuConfig(m_win=a.m_win, m_win_edge=a.m_win_edge, peak_k=a.peak_k,
                    peak_half_span_hz=a.peak_span * 1e6, bw_nominal_hz=a.bw_nom * 1e6,
                    centre_offset_hz=a.offset * 1e6,
                    prior_err_left_hz=a.prior_err[0] * 1e6,
                    prior_err_right_hz=a.prior_err[-1] * 1e6)
    if a.plot:
        import matplotlib
        if a.save is not None:
            matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, res = plot_cycle(model, cfg, a.seed, compact=a.compact)
        print(f"peak {res.peak_units - model.level_units:+.2f} units re truth, "
              f"threshold {res.abs_threshold}, BW per phase "
              + ", ".join(f"{b / 1e6:.3f}" for b in res.bw)
              + f" MHz (true {res.bw_true / 1e6:.3f}), D = {res.decimation}")
        if a.save is not None:
            a.save.mkdir(parents=True, exist_ok=True)
            out = a.save / (f"cycle_{a.noise}_snr{a.snr:g}_seed{a.seed}"
                            f"_mw{a.m_win}_mwe{a.m_win_edge}"
                            f"_off{a.offset:g}_prior{'_'.join(f'{e:g}' for e in a.prior_err)}"
                            f"{'_compact' if a.compact else ''}.png")
            fig.savefig(out, dpi=120)
            print(f"wrote {out}")
        else:
            plt.show()
        return

    rules = ("all", "crossing") if a.compare else ("all",)
    configs = [replace(cfg, m_win_edge=mwe, edge_slice=sl)
               for mwe in sorted({1, 2, 3, a.m_win_edge}) for sl in rules]
    rows = run_synthetic(configs, model, n_seeds=a.seeds)
    by = ["m_win_edge", "edge_slice"]
    df = add_fft_columns(summarise(rows, by), rows, by)
    print(f"synthetic: noise={model.noise}, peak-to-floor {model.snr_db:g} dB, "
          f"true BW {model.bw_true / 1e6:.3f} MHz, ideal D = "
          f"{int(model.fs // model.bw_true)}, m_win={a.m_win}, peak top{a.peak_k}, "
          f"{a.seeds} seeds")
    print("BW / FFT BW - 1 [%] (sd, 5th pct) and % cycles with D equal / larger "
          "(riskier) / smaller than the FFT's. Two FFT baselines on the "
          f"{cfg.nperseg}-point grid, same quantiser and rule: _m = frame-matched (peak "
          "from frame 1's windows, edges from frame 3's: the same data as the sparse "
          "method); no suffix = equal data (all the cycle's windows)")
    _show(df, by + ["vsFFT_m", "vsFFT_sd_m", "vsFFT_p5_m", "D_eq_m", "D_gt_m", "D_lt_m",
                    "vsFFT", "vsFFT_sd", "D_eq", "D_gt", "fail_pct"])


if __name__ == "__main__":
    main()
