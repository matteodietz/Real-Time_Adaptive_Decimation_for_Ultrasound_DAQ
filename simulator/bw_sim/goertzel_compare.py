"""Fixed-point Goertzel vs the direct-accumulation sparse DFT (same PICMUS data).

    python -m bw_sim.goertzel_compare [--seeds 100] [--save DIR]
    python -m bw_sim.goertzel_compare --iso      # word lengths Goertzel needs to match the RTL

Both see the same Q2.14 I/Q samples and Q2.14 Hann window (exact 32-bit windowed
product). The reference is a float DFT of those same integers, so the errors are
the arithmetic's only. Goertzel (non-integer bins):
    s[n] = xw[n] + 2cos(th) s[n-1] - s[n-2],   |X|^2 = |s[N-1] - e^{-j th} s[N-2]|^2
It is treated favourably: the state's binary point is set from the largest float
state seen on this data (no overflow, one spare bit), the final combination is
float, and the coefficient is rounded to nearest. Only the recursion is fixed
point. 27 x 18 bit is one DSP48E2 per real multiplication.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from . import fpga_model as fm
from .apu import ApuConfig, run_cycle
from .fpga_model import BinMeasurement, HardwareConfig
from .picmus_cycle import PicmusSystemSource, system_reference

HW = HardwareConfig(agc_peak=None)
MHZ = 1e6
XF = HW.IQ_FRAC + HW.WIN_FRAC              # fractional bits of the windowed sample


def windowed(x):
    """(..., N) complex float -> exact integer windowed samples (Q.28)."""
    w = fm._hann(x.shape[-1], False, HW.WIN_WIDTH, HW.WIN_FRAC)
    x = x * HW.fixed_gain
    return (fm._quantize(x.real, 16, 14) * w, fm._quantize(x.imag, 16, 14) * w)


def dft_float(xr, xi, th):
    e = np.exp(-1j * np.outer(np.arange(xr.shape[-1]), th))
    return ((xr + 1j * xi) @ e) / 2.0 ** XF


def direct(xr, xi, th, xb=32, ob=32, pb=32, af=56):
    """Accumulation A += (xw * osc) >> sh; xb/ob: operand widths, pb: phase width,
    af: accumulator fractional bits. 32/32/32/56 = fpga_model's widths; the RTL in
    thesis/rtl/src is 24/16/16/28 (STAGE1, OSC, PHASE, ACCUM_FRAC; windowed sample
    rounded, product floored)."""
    n = np.arange(xr.shape[-1])
    ph = np.rint(th / (2 * np.pi) * 2 ** pb)[:, None] * n
    a = 2 * np.pi * np.mod(ph, 2.0 ** pb) / 2 ** pb
    of = ob - 2
    oc, os_ = fm._quantize(np.cos(a), ob, of), fm._quantize(-np.sin(a), ob, of)
    dx = 32 - xb
    h = (1 << (dx - 1)) if dx else 0
    xr, xi = (xr + h) >> dx, (xi + h) >> dx
    sh = max(0, XF - dx + of - af)
    f = 2.0 ** (XF - dx + of - sh)
    re = np.stack([((xr * c - xi * s) >> sh).sum(-1) for c, s in zip(oc, os_)], -1)
    im = np.stack([((xr * s + xi * c) >> sh).sum(-1) for c, s in zip(oc, os_)], -1)
    return (re + 1j * im) / f


def goertzel_state_max(xr, xi, th):
    c = 2 * np.cos(th)
    m = 0.0
    for x in (xr, xi):
        s1 = s2 = np.zeros((x.shape[0], len(th)))
        for k in range(x.shape[1]):
            s1, s2 = x[:, k, None] / 2.0 ** XF + c * s1 - s2, s1
            m = max(m, float(np.abs(s1).max()))
    return m


def goertzel(xr, xi, th, sb, cb, int_bits, rounding=True):
    """sb/cb: state / coefficient width; state has int_bits integer bits."""
    sf, cf = sb - 1 - int_bits, cb - 2
    c = fm._quantize(2 * np.cos(th), cb, cf)
    half = (1 << (cf - 1)) if rounding else 0
    out = []
    lim = 1 << (sb - 1)
    ovf = False
    for x in (xr, xi):
        d = XF - sf
        xs = ((x + (1 << (d - 1) if rounding else 0)) >> d) if d > 0 else x << -d
        s1 = s2 = np.zeros((x.shape[0], len(th)), dtype=np.int64)
        for k in range(x.shape[1]):
            s1, s2 = xs[:, k, None] + ((c * s1 + half) >> cf) - s2, s1
            ovf |= bool((np.abs(s1) >= lim).any())
        out.append((s1 - np.exp(-1j * th) * s2) / 2.0 ** sf)
    if ovf:
        print(f"  ! state overflow at {sb}/{cb}, {int_bits} int bits")
    return out[0] + 1j * out[1]


# name -> (kind, kwargs)
METHODS = {
    "direct 32x32": ("d", dict(xb=32, ob=32)),
    "direct RTL 24x16": ("d", dict(xb=24, ob=16, pb=16, af=28)),
    "Goertzel 27x18 (1 DSP)": ("g", dict(sb=27, cb=18)),
    "Goertzel 27x18, trunc.": ("g", dict(sb=27, cb=18, rounding=False)),
    "Goertzel 32x16": ("g", dict(sb=32, cb=16)),
    "Goertzel 32x27": ("g", dict(sb=32, cb=27)),
    "Goertzel 32x32": ("g", dict(sb=32, cb=32)),
}


def run(kind, kw, xr, xi, th, ib):
    return direct(xr, xi, th, **kw) if kind == "d" else goertzel(xr, xi, th, int_bits=ib, **kw)


def log_units(a):
    """3 floor(log2 |A|^2) with A on the Q.24 grid the log stage sees."""
    p = np.trunc(a.real * 2.0 ** 24) ** 2 + np.trunc(a.imag * 2.0 ** 24) ** 2
    return 3.0 * np.floor(np.log2(np.maximum(p, 1)))


class ArithSource:
    """Wraps a PicmusSystemSource; only the DFT arithmetic differs."""
    def __init__(self, src, fs, kind, kw, ib):
        self.src, self.fs, self.kind, self.kw, self.ib = src, fs, kind, kw, ib

    def measure(self, freq_hz, frame, window):
        f = np.asarray(freq_hz, float)
        xr, xi = windowed(self.src.iq(frame, window)[None])
        th = 2 * np.pi * f / self.fs
        a = (dft_float(xr, xi, th) if self.kind == "f"
             else run(self.kind, self.kw, xr, xi, th, self.ib))
        return BinMeasurement(bin_hz=f, log_power=log_units(a[0]))


def iso_accuracy(xr, xi, fs):
    """Goertzel word lengths that match the RTL's direct accumulation
    (24x16 product, 16-bit phase, Q8.28 accumulator) on three bin groups:
    frame-1 bins, edge bins (low power), and bins close to 0 Hz. Only widths
    with state + coefficient <= 62 bits (the int64 model's limit)."""
    sets = {"frame-1 bins": np.linspace(-1.5e6, 1.5e6, 24),
            "edge bins": np.r_[np.linspace(-2.6e6, -1.6e6, 12), np.linspace(1.6e6, 2.6e6, 12)],
            "5-100 kHz": np.array([5e3, 2e4, 5e4, 1e5])}
    th = {k: 2 * np.pi * v / fs for k, v in sets.items()}
    refs = {k: dft_float(xr, xi, v) for k, v in th.items()}
    ib = int(np.ceil(np.log2(max(goertzel_state_max(xr, xi, v) for v in th.values())))) + 1
    db = lambda y, q: 10 * np.log10(np.abs(y) ** 2 / np.abs(q) ** 2)
    err = lambda k_, kw: {k: float(np.sqrt(np.mean(db(run(k_, kw, xr, xi, v, ib), refs[k]) ** 2)))
                          for k, v in th.items()}
    ours = err("d", dict(xb=24, ob=16, pb=16, af=28))
    print(f"RTL direct accumulation, rms dB: " + ", ".join(f"{k} {v:.3f}" for k, v in ours.items()))
    print(f"Goertzel ({ib} integer state bits), rms dB frame-1 / edge / 5-100 kHz; "
          "* = at least as accurate as the RTL on all three")
    for sb in (27, 30, 32, 34, 36):
        cells = []
        for cb in (18, 25, 27):
            if sb + cb > 62:
                continue
            e = err("g", dict(sb=sb, cb=cb))
            ok = all(e[k] <= ours[k] for k in e)
            cells.append(f"coef {cb}: {e['frame-1 bins']:.3f}/{e['edge bins']:.3f}/"
                         f"{e['5-100 kHz']:.3f}{'*' if ok else ' '}")
        print(f"  state {sb}: " + "   ".join(cells))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=100)
    ap.add_argument("--depth", type=float, default=0.5)
    ap.add_argument("--datasets", nargs="+",
                    default=["contrast_speckle", "carotid_cross", "carotid_long"])
    ap.add_argument("--save", type=Path, default=None)
    ap.add_argument("--iso", action="store_true", help="only the equal-accuracy word-length sweep")
    a = ap.parse_args()
    cfg = ApuConfig(m_ch=2)
    srcs, xs = [], []
    for ds in a.datasets:
        ref = system_reference(ds, a.depth, 256, 3, 2)
        for s in range(a.seeds):
            src = PicmusSystemSource(ref, s)
            srcs.append((ds, ref, src))
            xs.append(src.iq(0, 0))
    fs = srcs[0][1].fs
    xr, xi = windowed(np.array(xs))

    if a.iso:
        iso_accuracy(xr, xi, fs)
        return
    f1 = np.linspace(-1.5e6, 1.5e6, 24)                           # frame-1 bins
    grid = np.concatenate([[0.0], np.geomspace(5e3, 2.5e6, 40)])  # sweep
    th1, thg = 2 * np.pi * f1 / fs, 2 * np.pi * grid / fs
    m = max(goertzel_state_max(xr, xi, th1), goertzel_state_max(xr, xi, thg))
    ib = int(np.ceil(np.log2(m))) + 1
    acc = max(abs(np.cumsum((xr + 1j * xi) / 2.0 ** XF * np.exp(-1j * t * np.arange(256)),
                            axis=1)).max() for t in np.concatenate([th1, thg]))
    print(f"largest state |s| = {m:.0f} (Goertzel), |A| = {acc:.0f} (direct): "
          f"{np.log2(m / acc):.1f} extra bits; {ib} integer bits used")

    db = lambda y, r: 10 * np.log10(np.abs(y) ** 2 / np.abs(r) ** 2)
    r1, rg = dft_float(xr, xi, th1), dft_float(xr, xi, thg)
    curves = {}
    print(f"\nframe-1 bins, {len(xs)} windows: |error| [dB] rms / 99th pct / max, "
          "% of 8-bit log powers changed, peak (top-1) error rms / max [dB]; "
          "sweep: rms error at 0 / 5 / 50 / 200 kHz / 2 MHz [dB]")
    for name, (k, kw) in METHODS.items():
        y = run(k, kw, xr, xi, th1, ib)
        e = np.abs(db(y, r1))
        pk = 10 * np.log10((np.abs(y) ** 2).max(1) / (np.abs(r1) ** 2).max(1))
        ch = 100 * np.mean(log_units(y) != log_units(r1))
        g = np.sqrt(np.mean(db(run(k, kw, xr, xi, thg, ib), rg) ** 2, axis=0))
        curves[name] = g
        at = [g[np.argmin(np.abs(grid - q))] for q in (0, 5e3, 5e4, 2e5, 2e6)]
        print(f"{name:24s} {np.sqrt((e ** 2).mean()):9.2g} {np.quantile(e, .99):9.2g} "
              f"{e.max():9.2g} | {ch:5.2f} % | {np.sqrt((pk ** 2).mean()):9.2g} "
              f"{np.abs(pk).max():9.2g} | " + " ".join(f"{v:8.2g}" for v in at))

    print("\nfull 3-frame cycle vs the same cycle with a float DFT: "
          "threshold changed, rms |BW change| [kHz], D changed, D larger [%]")
    base = [run_cycle(ArithSource(s, r.fs, "f", {}, ib), r.scene(), cfg) for _, r, s in srcs]
    for name, (k, kw) in METHODS.items():
        res = [run_cycle(ArithSource(s, r.fs, k, kw, ib), r.scene(), cfg) for _, r, s in srcs]
        ok = [(p, q) for p, q in zip(res, base) if not p.failed and not q.failed]
        print(f"{name:24s} {100 * np.mean([p.abs_threshold != q.abs_threshold for p, q in ok]):6.2f} % "
              f"{np.sqrt(np.mean([(p.bw[-1] - q.bw[-1]) ** 2 for p, q in ok])) / 1e3:8.2f} kHz "
              f"{100 * np.mean([p.decimation != q.decimation for p, q in ok]):6.2f} % "
              f"{100 * np.mean([p.decimation > q.decimation for p, q in ok]):6.2f} %  "
              f"(failed {sum(p.failed for p in res)} vs {sum(q.failed for q in base)} of {len(res)})")

    import matplotlib
    if a.save:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(7, 4.4), layout="constrained")
    for name, g in curves.items():
        ax.loglog(grid[1:] / MHZ, g[1:], "-" if name.startswith("G") else "k-" if "32" in name
                  else "k--", lw=1.6, label=name)
    ax.axhline(3, color="0.6", ls=":", label="3 dB log-power step")
    ax.set(xlabel="bin frequency [MHz]", ylabel="rms power error [dB]")
    ax.legend(fontsize=9, ncol=2)
    if a.save:
        a.save.mkdir(parents=True, exist_ok=True)
        fig.savefig(a.save / "goertzel_compare.png", dpi=200)
    else:
        plt.show()


if __name__ == "__main__":
    main()
