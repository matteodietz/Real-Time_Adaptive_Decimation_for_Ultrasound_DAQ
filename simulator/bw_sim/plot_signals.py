"""
Look at the PICMUS data the harness runs on, in time and frequency.

    python -m bw_sim.plot_signals                         # show interactively
    python -m bw_sim.plot_signals --save plots            # write PNGs instead
    python -m bw_sim.plot_signals --dataset carotid_long --depth 1.0 --element 40

Figure 1 -- time domain
    raw RF of one element over the full depth, signal level and noise floor vs
    depth over all lines, an RF zoom at the analysis depth, the analysis window
    as the FPGA sees it, the channel-data image, and the envelope histogram
    against Rayleigh.

Figure 2 -- frequency domain
    one frame's periodogram with the 24 bit-exact sparse-DFT bins against the
    measured reference, averaging over frames, per-bin power statistics, the
    spectrum vs depth, all datasets side by side, and the raw RF spectrum with
    the acquisition filter's cliff.

"Reference" everywhere is ``picmus.reference``: the Hann periodogram of the
analysis span averaged over all 75 angles x 128 elements -- the ground truth
the sweeps are scored against.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
from scipy import signal as sps

from . import picmus
from .apu import ApuConfig, place_edge_bins
from .fpga_model import HardwareConfig, process_window

MHZ = 1e6


def hann(n: int) -> np.ndarray:
    return 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n)


def db(x) -> np.ndarray:
    return 10.0 * np.log10(np.maximum(x, 1e-300))


def periodogram(x: np.ndarray, fs: float, nfft: int) -> tuple[np.ndarray, np.ndarray]:
    w = hann(x.shape[-1])
    X = np.fft.fftshift(np.fft.fft(x * w, nfft, axis=-1), axes=-1)
    return np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs)), np.abs(X) ** 2


def mark_truth(a, ref) -> None:
    a.axhline(-ref.drop_db, color="C3", ls=":", lw=1, label=f"-{ref.drop_db:g} dB")
    for fe in (ref.f_lo, ref.f_hi):
        a.axvline(fe / MHZ, color="C3", lw=0.8, ls="--")


# ---------------------------------------------------------------------------

def fig_time(data: picmus.PicmusData, ref: picmus.Reference, angle: int,
             element: int) -> plt.Figure:
    rf, fs_rf = picmus.load_rf(data.name, angle)
    line_rf = rf[element].astype(float)
    iq = np.asarray(data.iq[angle, element]).astype(complex)
    z_bb = data.depth_cm(np.arange(data.n_samples))
    z_rf = 0.5 * data.c * (data.t0 + np.arange(len(line_rf)) / fs_rf) * 100
    z0, z1 = data.depth_cm(ref.start), data.depth_cm(ref.start + ref.span)

    fig, ax = plt.subplots(2, 3, figsize=(18, 9))
    fig.suptitle(f"PICMUS {data.name} -- time domain   (angle {angle} = "
                 f"{np.degrees(data.angles[angle]):+.1f} deg, element {element}; "
                 f"analysis window {z0:.2f}-{z1:.2f} cm shaded)", fontsize=12)

    # (a) raw RF, full line
    a = ax[0, 0]
    a.plot(z_rf, line_rf, lw=0.4)
    a.axvspan(z0, z1, color="C1", alpha=0.25)
    a.set(title=f"Raw RF, one element (fs = {fs_rf / MHZ:.3f} MHz, as stored)",
          xlabel="depth [cm]", ylabel="amplitude [a.u.]")

    # (b) level vs depth
    a = ax[0, 1]
    blk = 64
    nb = data.n_samples // blk
    p_all = np.array([np.mean(np.abs(np.asarray(data.iq[::5, :, i * blk:(i + 1) * blk])) ** 2)
                      for i in range(nb)])
    p_line = np.array([np.mean(np.abs(iq[i * blk:(i + 1) * blk]) ** 2) for i in range(nb)])
    zc = data.depth_cm((np.arange(nb) + 0.5) * blk)
    ref_p = p_all.max()
    a.plot(z_bb, db(np.abs(iq) ** 2 / ref_p), lw=0.3, color="0.6", label="|IQ|^2, this line")
    a.plot(zc, db(p_line / ref_p), lw=1.2, color="C0", label="this line, 64-sample mean")
    a.plot(zc, db(p_all / ref_p), lw=1.8, color="k", label="all lines, mean")
    a.axhline(db(ref.deep_rms ** 2 / ref_p), color="C3", ls="-.", lw=1,
              label="deep-region level (noise proxy)")
    a.axvspan(z0, z1, color="C1", alpha=0.25)
    a.set(ylim=(-70, 10), title="Baseband power vs depth -- no TGC, so SNR falls with depth",
          xlabel="depth [cm]", ylabel="dB re max")
    a.legend(fontsize=7, loc="upper right")

    # (c) RF zoom at the analysis depth, at the 125 MHz ADC rate
    a = ax[0, 2]
    up = sps.resample_poly(line_rf, 15625, 2604)          # 20.832 -> 125 MHz
    fs_up = fs_rf * 15625 / 2604
    t_up = data.t0 + np.arange(len(up)) / fs_up
    tc = 2 * (z0 / 100) / data.c
    sel = (t_up >= tc) & (t_up < tc + 3e-6)
    t_bb = data.t0 + np.arange(data.n_samples) / data.fs
    env = np.interp(t_up[sel], t_bb, np.abs(iq))
    a.plot(t_up[sel] * 1e6, up[sel], lw=0.8, label="RF at the 125 MHz ADC rate")
    a.plot(t_up[sel] * 1e6, env, "k", lw=1, label="|IQ| (virtual-AFE output)")
    a.plot(t_up[sel] * 1e6, -env, "k", lw=1)
    a.set(title=f"RF zoom, 3 us from {z0:.2f} cm", xlabel="time [us]",
          ylabel="amplitude [a.u.]")
    a.legend(fontsize=7, loc="upper right")

    # (d) the analysis window as the FPGA sees it
    a = ax[1, 0]
    seg = iq[ref.start:ref.start + 256] / ref.rms
    ts = np.arange(256) / data.fs * 1e6
    a.plot(ts, seg.real, lw=0.8, label="I")
    a.plot(ts, seg.imag, lw=0.8, alpha=0.8, label="Q")
    a.plot(ts, np.abs(seg), "k", lw=1, label="|IQ|")
    a.plot(ts, (seg * hann(256)).real, "C3--", lw=0.8, label="I x Hann (DFT input)")
    a.set(title=f"Analysis window: 256 samples at {data.fs / MHZ:.2f} MHz "
                f"(unit mean power at this depth)",
          xlabel="time in window [us]", ylabel="amplitude")
    a.legend(fontsize=7, loc="upper right", ncol=2)

    # (e) channel-data image
    a = ax[1, 1]
    img = 20 * np.log10(np.abs(np.asarray(data.iq[angle])) + 1e-12)
    img -= np.percentile(img, 99.9)
    a.imshow(img.T, aspect="auto", cmap="gray", vmin=-60, vmax=0,
             extent=(0, data.n_elements, z_bb[-1], z_bb[0]))
    a.axhspan(z0, z1, color="C1", alpha=0.25)
    a.axvline(element + 0.5, color="C0", lw=0.8)
    a.set(title="Channel data |IQ| in dB, this angle (not beamformed)",
          xlabel="element", ylabel="depth [cm]")

    # (f) envelope statistics at the analysis depth
    a = ax[1, 2]
    e = np.abs(np.asarray(data.iq[:, :, ref.start:ref.start + ref.span])).ravel() / ref.rms
    e = np.random.default_rng(0).choice(e, min(len(e), 400_000), replace=False)
    a.hist(e, bins=150, density=True, alpha=0.6, label="|IQ|, all lines in the window")
    r = np.linspace(0, np.percentile(e, 99.9), 400)
    ms = np.mean(e ** 2)
    a.plot(r, 2 * r / ms * np.exp(-r ** 2 / ms), "k", lw=1.5, label="Rayleigh, same power")
    a.set(title=f"Envelope histogram -- mean/std {e.mean() / e.std():.3f} (Rayleigh 1.913)",
          xlabel="|IQ| / rms", ylabel="pdf", xlim=(0, r[-1]))
    a.legend(fontsize=8)

    fig.tight_layout()
    return fig


def fig_freq(data: picmus.PicmusData, ref: picmus.Reference, angle: int,
             element: int) -> plt.Figure:
    nfft = 4096
    s0, n = ref.start, ref.span
    f_ref, psd_ref = ref.f_hz, ref.psd_db

    fig, ax = plt.subplots(2, 3, figsize=(18, 9.5))
    fig.suptitle(f"PICMUS {data.name} -- frequency domain, window at {ref.depth_cm:.2f} cm "
                 f"(complex baseband, f_demod {data.f_demod / MHZ:.3f} MHz; true -30 dB "
                 f"band {ref.f_lo / MHZ:+.2f} .. {ref.f_hi / MHZ:+.2f} MHz, "
                 f"BW {ref.bw / MHZ:.3f} MHz)", fontsize=12)

    # common scale: the reference peak at 0 dB, in absolute periodogram units
    xa = np.asarray(data.iq[:, :, s0:s0 + n]).reshape(-1, n).astype(complex)
    _, p_sub = periodogram(xa[::7], data.fs, nfft)
    pk = p_sub.mean(0).max()

    # (a) one frame + sparse-DFT bins
    a = ax[0, 0]
    x = np.asarray(data.iq[angle, element, s0:s0 + n]).astype(complex)
    f, P = periodogram(x, data.fs, nfft)
    a.plot(f / MHZ, db(P / pk), lw=0.8, label="this frame, Hann periodogram")
    a.plot(f_ref / MHZ, psd_ref, "k", lw=1.5, label="reference (all lines)")
    hw = HardwareConfig(agc_peak=None)
    bins = place_edge_bins(ref.centre, ref.f_lo, ref.f_hi, ApuConfig().delta_f_fine,
                           ApuConfig())
    res = process_window(x / ref.rms, bins, data.fs, hw)
    # clip value = A_float * 2^24, so |A_float|^2 = 2^(units/3) / 2^48, where
    # A_float is the DFT of (gain * x / rms); undo gain and rms to compare
    p_fpga = 2.0 ** (res.log_power / 3.0) / 2.0 ** 48 / hw.fixed_gain ** 2 * ref.rms ** 2
    a.plot(res.bin_hz / MHZ, db(p_fpga / pk), "o", ms=5, mfc="none", color="C2",
           label="24 sparse-DFT bins (bit-exact, 3 dB steps)")
    mark_truth(a, ref)
    a.set(xlim=(-6, 6), ylim=(-70, 15), xlabel="baseband frequency [MHz]",
          ylabel="dB re reference peak", title="One frame vs the reference (EDGE-phase bins)")
    a.legend(fontsize=7, loc="lower center")

    # (b) averaging over frames
    a = ax[0, 1]
    for m, c in ((4, "C1"), (16, "C0")):
        a0 = max(0, min(angle - m, data.n_angles - 2 * m))
        xs = np.asarray(data.iq[a0:a0 + 2 * m:2, element, s0:s0 + n]).astype(complex)
        _, Pm = periodogram(xs, data.fs, nfft)
        a.plot(f / MHZ, db(Pm.mean(0) / pk), lw=0.9, color=c,
               label=f"mean of {len(xs)} frames (angle stride 2), one element")
    a.plot(f_ref / MHZ, psd_ref, "k", lw=1.5, label="reference")
    for d_ in (29, 31):
        lo, hi = picmus._outer_crossings(f_ref, psd_ref, d_)
        a.plot([lo / MHZ, hi / MHZ], [-d_, -d_], "|", color="C3", ms=9)
    mark_truth(a, ref)
    a.set(xlim=(-6, 6), ylim=(-70, 15), xlabel="baseband frequency [MHz]",
          ylabel="dB re reference peak",
          title="Averaging frames converges to the reference\n"
                "(red ticks: reference edges at -29 / -31 dB)")
    a.legend(fontsize=7, loc="lower center")

    # (c) per-bin power statistics at the band centre
    a = ax[0, 2]
    tw = np.exp(-2j * np.pi * ref.centre * np.arange(n) / data.fs)
    pb = np.abs((xa * hann(n)) @ tw) ** 2
    lev = np.mean(np.abs(xa) ** 2, axis=1)
    for v, lab, c in ((pb / pb.mean(), "pooled over lines", "C0"),
                      ((pb / lev) / (pb / lev).mean(), "each line normalised", "C1")):
        a.hist(v, bins=120, density=True, histtype="step", lw=1.2, color=c,
               label=f"{lab}: std/mean {v.std():.2f}")
    u = np.linspace(0, 10, 400)
    a.plot(u, np.exp(-u), "k", lw=1.5, label="exponential (chi^2, 2 DOF)")
    a.set(yscale="log", xlim=(0, 10), ylim=(1e-4, 2), xlabel="bin power / mean",
          ylabel="pdf",
          title=f"Bin power at the band centre, {len(pb)} lines\n"
                f"(pure speckle lies between the two curves)")
    a.legend(fontsize=7)

    # (d) spectrum vs depth, absolute level
    a = ax[1, 0]
    depths = [z for z in (1.0, 2.0, 3.0, 4.0, 5.0, 7.0)
              if data.sample_at(z) + n <= data.n_samples - 512]
    refs = [picmus.reference(data, data.sample_at(z), n, max_lines=3000) for z in depths]
    p0 = max(r.rms for r in refs) ** 2
    cmap = plt.get_cmap("viridis")
    for i, (z, r) in enumerate(zip(depths, refs)):
        a.plot(r.f_hz / MHZ, r.psd_db + db(r.rms ** 2 / p0),
               color=cmap(i / max(1, len(depths) - 1)), lw=1,
               label=f"{z:g} cm: BW {r.bw / MHZ:.2f} MHz, SNR>={r.snr_db:.0f} dB")
    a.set(xlim=(-8, 8), ylim=(-80, 5), xlabel="baseband frequency [MHz]",
          ylabel="dB re loudest depth", title="Reference spectrum vs depth (absolute level)")
    a.legend(fontsize=7, loc="upper right")

    # (e) all datasets
    a = ax[1, 1]
    defaults = {"contrast_speckle": 2.5, "resolution_distortion": 2.0, "carotid_cross": 1.0,
                "carotid_long": 1.0, "contrast_speckle_simu": 2.0,
                "resolution_distortion_simu": 1.5}
    for i, (name, z) in enumerate(defaults.items()):
        try:
            d_ = picmus.load(name)
        except Exception as exc:                       # dataset missing: skip it
            print(f"[skip] {name}: {exc}")
            continue
        r = picmus.reference(d_, d_.sample_at(z), n, max_lines=3000)
        a.plot(r.f_hz / MHZ, r.psd_db, lw=1, color=f"C{i}",
               ls="--" if "simu" in name else "-",
               label=f"{name} @ {z:g} cm: {r.bw / MHZ:.2f} MHz")
    a.axhline(-30, color="C3", ls=":", lw=1)
    a.set(xlim=(-6, 6), ylim=(-80, 5), xlabel="baseband frequency [MHz]",
          ylabel="dB re own peak", title="All PICMUS sets (dashed = Field II simulation)")
    a.legend(fontsize=7, loc="lower center")

    # (f) raw RF spectrum
    a = ax[1, 2]
    rf, fs_rf = picmus.load_rf(data.name, angle)
    n_rf = int(round(n * fs_rf / data.fs))
    s_rf = int(round(s0 * fs_rf / data.fs))
    seg = rf[:, s_rf:s_rf + n_rf].astype(float)
    R = (np.abs(np.fft.rfft(seg * hann(n_rf), 4096, axis=1)) ** 2).mean(0)
    f_rf = np.fft.rfftfreq(4096, 1 / fs_rf)
    a.plot(f_rf / MHZ, db(R / R.max()), lw=1, label="raw RF, 128 elements, this angle")
    a.axvspan(data.f_demod * (1 - 0.435) / MHZ, data.f_demod * (1 + 0.435) / MHZ,
              color="C2", alpha=0.12, label="virtual-AFE ideal BPF passband (87 %)")
    for fe in (ref.f_lo, ref.f_hi):
        a.axvline((fe + data.f_demod) / MHZ, color="C3", lw=0.8, ls="--")
    a.axhline(-30, color="C3", ls=":", lw=1)
    a.set(xlim=(0, fs_rf / 2 / MHZ), ylim=(-130, 5), xlabel="RF frequency [MHz]",
          ylabel="dB re peak",
          title="Raw RF spectrum: a band-limiting filter is already in the data\n"
                "(red dashed = true -30 dB edges)")
    a.legend(fontsize=7, loc="upper right")

    fig.tight_layout()
    return fig


def main() -> None:
    p = argparse.ArgumentParser(description="Plot PICMUS data in time and frequency")
    p.add_argument("--dataset", default="contrast_speckle", choices=sorted(picmus.DATASETS))
    p.add_argument("--depth", type=float, default=2.5, help="analysis start depth [cm]")
    p.add_argument("--angle", type=int, default=None, help="angle index (default: 0 deg)")
    p.add_argument("--element", type=int, default=64)
    p.add_argument("--save", type=Path, default=None,
                   help="directory to write PNGs to instead of showing")
    args = p.parse_args()

    data = picmus.load(args.dataset)
    ref = picmus.reference(data, data.sample_at(args.depth), 256)
    angle = int(np.argmin(np.abs(data.angles))) if args.angle is None else args.angle

    f1 = fig_time(data, ref, angle, args.element)
    f2 = fig_freq(data, ref, angle, args.element)

    if args.save is not None:
        args.save.mkdir(parents=True, exist_ok=True)
        tag = f"{args.dataset}_{args.depth:g}cm"
        f1.savefig(args.save / f"picmus_time_{tag}.png", dpi=120)
        f2.savefig(args.save / f"picmus_freq_{tag}.png", dpi=120)
        print(f"wrote {args.save}/picmus_time_{tag}.png and picmus_freq_{tag}.png")
    else:
        plt.show()


if __name__ == "__main__":
    main()
