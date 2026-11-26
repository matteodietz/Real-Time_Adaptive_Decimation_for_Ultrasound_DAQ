"""
Validation checks, on real PICMUS channel data.

Nothing produced by the grid is worth looking at until these pass. With
synthetic data these checks confirmed that the generator obeyed its own model;
with real data they do something more useful: they *measure* whether the
premises of the study hold for an actual transducer -- exponential bin
statistics, a well-defined -30 dB edge, the pipeline's headroom at real signal
levels -- and record the properties of the data that the synthetic model got
wrong (band-limiting filter, depth-dependent SNR, frame-to-frame correlation).

Run with::

    python -m bw_sim.validate
    python -m bw_sim.validate --dataset carotid_long --depth 1.0
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

from . import picmus
from .fpga_model import HardwareConfig, peak_report, process_samples, process_window

# 10*log10 of the ratio between the arithmetic and geometric mean of an
# exponential random variable: gamma / ln(10) * 10 = 2.5068 dB
EULER_GAMMA = 0.5772156649015329
AM_GM_GAP_DB = 10.0 * EULER_GAMMA / np.log(10.0)


class Checks:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []

    def record(self, name: str, ok: bool, detail: str) -> None:
        self.rows.append((name, bool(ok), detail))

    def close(self, name: str, got: float, want: float, tol: float,
              unit: str = "") -> None:
        ok = abs(got - want) <= tol
        self.record(name, ok, f"got {got:+.4g}{unit}, expected {want:+.4g}{unit} "
                              f"(tol {tol:.3g}{unit})")

    def report(self) -> bool:
        width = max(len(n) for n, _, _ in self.rows)
        print()
        print("=" * (width + 60))
        print("VALIDATION")
        print("=" * (width + 60))
        for name, ok, detail in self.rows:
            print(f"  [{'PASS' if ok else 'FAIL'}] {name:<{width}}  {detail}")
        n_fail = sum(1 for _, ok, _ in self.rows if not ok)
        print("-" * (width + 60))
        print(f"  {len(self.rows) - n_fail}/{len(self.rows)} passed")
        print("=" * (width + 60))
        return n_fail == 0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _random_lines(data: picmus.PicmusData, start: int, n: int, n_lines: int,
                  rng: np.random.Generator) -> np.ndarray:
    """Independent single-element windows: random angle and element each."""
    a = rng.integers(0, data.n_angles, n_lines)
    e = rng.integers(0, data.n_elements, n_lines)
    return np.stack([np.asarray(data.iq[ai, ei, start:start + n])
                     for ai, ei in zip(a, e)]).astype(complex)


def _periodogram_at(x: np.ndarray, bins: np.ndarray, fs: float) -> np.ndarray:
    """|DFT|^2 of Hann-windowed rows at arbitrary frequencies (float reference)."""
    n = x.shape[-1]
    kern = np.exp(-2j * np.pi * np.outer(bins / fs, np.arange(n)))
    win = 0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / n)
    return np.abs((x * win) @ kern.T) ** 2


def _crossings(f: np.ndarray, db: np.ndarray, drop_db: float = 30.0) -> tuple[float, float]:
    return picmus._outer_crossings(f, db - db.max(), drop_db)


# ---------------------------------------------------------------------------
# premises
# ---------------------------------------------------------------------------

def _bin_stats(power: np.ndarray) -> tuple[float, float]:
    """(mean std/mean, mean AM-GM gap in dB) over the bins (columns)."""
    ratio = float(np.mean(power.std(axis=0) / power.mean(axis=0)))
    gap = float(np.mean(10 * np.log10(power.mean(axis=0))
                        - np.mean(10 * np.log10(power), axis=0)))
    return ratio, gap


def _bracket(checks: Checks, name: str, pooled: float, normed: float,
             want: float, tol: float, unit: str = "") -> None:
    """Real data has no single "speckle-only" number. Pooling lines adds the
    line-to-line level variation (pushes the statistic up); normalising each
    line by its own power conditions part of the speckle away (pushes it
    down). Exponential speckle means the expected value lies between them."""
    ok = (normed - tol) <= want <= (pooled + tol)
    checks.record(name, ok, f"per-line-normalised {normed:.3f}{unit} <= {want:.3f}{unit} "
                            f"<= pooled {pooled:.3f}{unit} (tol {tol:g})")


def check_speckle_statistics(checks: Checks, data, ref, n_lines: int = 3000) -> None:
    """Per-bin power at the spectral peak must be exponential: std/mean = 1 and
    AM/GM gap = 2.51 dB. The premise of the study, measured on real lines."""
    bins = np.linspace(ref.centre - ref.sigma_equiv, ref.centre + ref.sigma_equiv, 9)
    x = _random_lines(data, ref.start, 256, n_lines, np.random.default_rng(12345))
    power = _periodogram_at(x, bins, data.fs)
    level = np.mean(np.abs(x) ** 2, axis=1, keepdims=True)

    r_pool, g_pool = _bin_stats(power)
    r_norm, g_norm = _bin_stats(power / level)
    _bracket(checks, "speckle: std/mean per bin brackets 1 (exponential)",
             r_pool, r_norm, 1.0, 0.1)
    _bracket(checks, "speckle: AM-GM gap brackets 2.51 dB", g_pool, g_norm,
             AM_GM_GAP_DB, 0.3, " dB")
    checks.record("data: line-to-line level spread (measured)", True,
                  f"{np.std(10 * np.log10(level)):.1f} dB std across lines -- what "
                  f"inflates the pooled statistics")


def check_log_averaging(checks: Checks, data, ref, n_groups: int = 1500) -> None:
    """Averaging M log values from independent lines must cut the spread by
    ~sqrt(M) and dither the 3 dB quantisation below one step."""
    cfg = HardwareConfig(agc_peak=None)
    m_win = 4
    bins = np.linspace(ref.centre - 0.5 * ref.sigma_equiv,
                       ref.centre + 0.5 * ref.sigma_equiv, 5)
    x = _random_lines(data, ref.start, 256, n_groups * m_win,
                      np.random.default_rng(999)) / ref.rms
    lp = np.array([process_window(w, bins, data.fs, cfg).log_power for w in x])

    grid_ok = bool(np.all(lp % cfg.POWER_SCALE == 0)) and bool(np.all(lp <= cfg.power_max))
    checks.record("log power: on the 3*log2 grid, within width", grid_ok,
                  f"{len(np.unique(lp))} distinct values, max {int(lp.max())}")

    centre = lp[:, lp.shape[1] // 2].reshape(n_groups, m_win)
    std1 = float(centre[:, 0].std())
    stdm = float(centre.mean(axis=1).std())
    checks.close(f"log averaging: std reduction over M={m_win} (independent lines)",
                 std1 / stdm, np.sqrt(m_win), 0.3)

    resolution = float(np.min(np.diff(np.unique(np.round(centre.mean(axis=1), 6)))))
    checks.record("log averaging: dithered resolution < 1 step",
                  resolution < cfg.POWER_SCALE,
                  f"{resolution:.3g} units vs {cfg.POWER_SCALE} unquantised")


# ---------------------------------------------------------------------------
# ground truth
# ---------------------------------------------------------------------------

def check_reference(checks: Checks, data, ref) -> None:
    """The measured truth must be stable: two disjoint halves of the lines
    (even / odd angles) must agree on the bandwidth."""
    halves = []
    for par in (0, 1):
        sub = picmus.PicmusData(data.name, np.asarray(data.iq[par::2]),
                                data.angles[par::2], data.fs, data.f_demod, data.c, data.t0)
        halves.append(picmus.reference(sub, ref.start, ref.span))
    d_bw = 100 * (halves[0].bw - halves[1].bw) / ref.bw
    checks.close("truth: BW agreement between line halves", d_bw, 0.0, 1.0, " %")
    checks.record("truth: measured reference",
                  True,
                  f"{ref.dataset} @ {ref.depth_cm:.2f} cm: -30 dB "
                  f"[{ref.f_lo/1e6:+.3f}, {ref.f_hi/1e6:+.3f}] MHz, BW {ref.bw/1e6:.3f} MHz "
                  f"(RF {(ref.f_lo + data.f_demod)/1e6:.2f}-{(ref.f_hi + data.f_demod)/1e6:.2f}); "
                  f"-6 dB centre {ref.centre/1e6:+.3f} MHz, sigma_eq {ref.sigma_equiv/1e6:.3f} MHz; "
                  f"{ref.n_lines} lines")


def check_pipeline_edges(checks: Checks, data, ref, n_lines: int = 300) -> None:
    """The fixed-point sparse DFT, averaged over many lines on a dense bin set,
    must reproduce the float reference edges."""
    cfg = HardwareConfig(agc_peak=None)
    half = 0.75 * ref.bw
    bins = np.linspace(ref.centre - half, ref.centre + half, 161)
    x = _random_lines(data, ref.start, ref.span, n_lines,
                      np.random.default_rng(4)) / ref.rms

    acc_f = np.zeros(len(bins))
    acc_q = np.zeros(len(bins))
    for w in x:
        r = process_window(w, bins, data.fs, cfg)
        acc_f += r.debug_power_float
        acc_q += 2.0 ** (r.log_power / 3.0)
    bin_hz = r.bin_hz
    ref_lo, ref_hi = ref.f_lo, ref.f_hi

    # the reference itself, from the same lines, as the like-for-like target
    p_ref = _periodogram_at(x, bin_hz, data.fs).mean(axis=0)
    lo_r, hi_r = _crossings(bin_hz, 10 * np.log10(p_ref))
    lo_f, hi_f = _crossings(bin_hz, 10 * np.log10(acc_f))
    checks.close("edges: fixed-point accumulators vs float, same lines",
                 100 * ((hi_f - lo_f) - (hi_r - lo_r)) / ref.bw, 0.0, 0.5, " %")

    lo_q, hi_q = _crossings(bin_hz, 10 * np.log10(acc_q))
    checks.close("edges: after 3 dB quantisation (linear average)",
                 100 * ((hi_q - lo_q) - (hi_r - lo_r)) / ref.bw, 0.0, 6.0, " %")



def check_conditioning(checks: Checks, ref) -> None:
    """The truth is only meaningful if it does not jump when the threshold
    moves by a quantiser step. On the PICMUS experimental sets the spectrum
    has a flat shoulder near -30 dB just before the acquisition-filter cliff;
    at some depths the -30 dB crossing sits on it and a 1 dB change in
    threshold moves the bandwidth by >10 %. Grid results at such a depth
    measure the shoulder, not the estimator."""
    bws = {}
    for d in (29.0, 30.0, 31.0):
        lo, hi = picmus._outer_crossings(ref.f_hz, ref.psd_db, d)
        bws[d] = hi - lo
    worst = 100 * max(abs(bws[29.0] - bws[30.0]), abs(bws[31.0] - bws[30.0])) / bws[30.0]
    checks.record("truth: well-conditioned (BW change per +/-1 dB < 5 %)", worst < 5.0,
                  f"BW at -29/-30/-31 dB: {bws[29.0]/1e6:.2f}/{bws[30.0]/1e6:.2f}/"
                  f"{bws[31.0]/1e6:.2f} MHz -> {worst:.1f} % per dB")


# ---------------------------------------------------------------------------
# channels and frames
# ---------------------------------------------------------------------------

def check_channels(checks: Checks, data, ref, n_lines: int = 600) -> None:
    """Adjacent-element correlation, and Finding 1 on real data: coherent
    averaging of adjacent elements must leave the per-bin statistics
    exponential."""
    rng = np.random.default_rng(7)
    s, n = ref.start, 256
    a = rng.integers(0, data.n_angles, n_lines)
    e = rng.integers(0, data.n_elements - 4, n_lines)
    blk = np.stack([np.asarray(data.iq[ai, ei:ei + 4, s:s + n])
                    for ai, ei in zip(a, e)]).astype(complex)      # (lines, 4, n)

    x0, x1 = blk[:, 0], blk[:, 1]
    corr = np.abs(np.sum(np.conj(x0) * x1, axis=1)) / np.sqrt(
        np.sum(np.abs(x0) ** 2, axis=1) * np.sum(np.abs(x1) ** 2, axis=1))
    checks.record("channels: adjacent-element |correlation| (measured)", True,
                  f"median {np.median(corr):.2f}, IQR {np.percentile(corr, 25):.2f}-"
                  f"{np.percentile(corr, 75):.2f}")

    bins = np.linspace(ref.centre - 0.5 * ref.sigma_equiv,
                       ref.centre + 0.5 * ref.sigma_equiv, 5)
    for m in (2, 4):
        avg = blk[:, :m].mean(axis=1)
        p = _periodogram_at(avg, bins, data.fs)
        level = np.mean(np.abs(avg) ** 2, axis=1, keepdims=True)
        _bracket(checks, f"channels: std/mean still brackets 1 after coherent M={m}",
                 _bin_stats(p)[0], _bin_stats(p / level)[0], 1.0, 0.1)


def check_frame_correlation(checks: Checks, data, ref, n_pairs: int = 800) -> None:
    """How independent are successive frames (transmit angles) at one depth?
    Decides how much m_win averaging can buy. Diagnostic."""
    bins = np.linspace(ref.centre - ref.sigma_equiv, ref.centre + ref.sigma_equiv, 9)
    rng = np.random.default_rng(21)
    parts = []
    for stride in (1, 2, 4):
        a = rng.integers(0, data.n_angles - stride, n_pairs)
        e = rng.integers(0, data.n_elements, n_pairs)
        x = np.stack([np.asarray(data.iq[ai, ei, ref.start:ref.start + 256])
                      for ai, ei in zip(a, e)]).astype(complex)
        y = np.stack([np.asarray(data.iq[ai + stride, ei, ref.start:ref.start + 256])
                      for ai, ei in zip(a, e)]).astype(complex)
        px, py = _periodogram_at(x, bins, data.fs), _periodogram_at(y, bins, data.fs)
        c = np.mean([np.corrcoef(px[:, k], py[:, k])[0, 1] for k in range(len(bins))])
        parts.append(f"stride {stride}: {c:.2f}")
    checks.record("frames: bin-power correlation between transmits", True,
                  ", ".join(parts) + "  (0 = independent looks, 1 = same speckle)")


# ---------------------------------------------------------------------------
# pipeline
# ---------------------------------------------------------------------------

def check_pipeline_headroom(checks: Checks, data, ref, n_lines: int = 400) -> None:
    """Q8.28 accumulator headroom at the fixed gain the cycle uses, on real signal levels
    (unit mean power at this depth; real data is heavier-tailed than speckle)."""
    cfg = HardwareConfig(agc_peak=None)
    bins = np.linspace(ref.f_lo - 0.5e6, ref.f_hi + 0.5e6, 24)
    x = _random_lines(data, ref.start, 256, n_lines, np.random.default_rng(31)) / ref.rms

    worst, n_ovf, n_sat = 0, 0, 0
    lim = (1 << (cfg.IQ_WIDTH - 1)) / (1 << cfg.IQ_FRAC)
    for w in x:
        res = process_window(w, bins, data.fs, cfg)
        n_ovf += res.overflowed
        n_sat += bool(np.any(np.abs(w.real * cfg.fixed_gain) >= lim)
                      or np.any(np.abs(w.imag * cfg.fixed_gain) >= lim))
        worst = max(worst, int(np.abs(res.accum_re).max()), int(np.abs(res.accum_im).max()))
    headroom = (cfg.ACCUM_WIDTH - 1) - worst.bit_length()
    checks.record("pipeline: no accumulator overflow at fixed gain", n_ovf == 0,
                  f"{n_ovf}/{n_lines} windows overflowed; peak |A| uses "
                  f"{worst.bit_length()} of {cfg.ACCUM_WIDTH - 1} bits ({headroom} headroom); "
                  f"{n_sat}/{n_lines} windows saturate the Q2.14 input")


RTL_DIR = Path(__file__).resolve().parents[2] / "rtl"     # thesis/rtl


def _rtl_cases(path: Path):
    """Test cases of a top_tb vector file: steps fed to the RTL, window, and the
    windowed I/Q samples."""
    def s16(h):
        v = int(h, 16)
        return v - (1 << 16) if v >= 1 << 15 else v
    lines = [l for l in path.read_text().splitlines() if l.strip() and not l.startswith("#")]
    for i in range(0, len(lines) - 7, 8):
        _, _, wsz, dly = map(int, lines[i + 1].split()[:4])
        iq = [[s16(h) for h in lines[i + k].split()][dly:dly + wsz] for k in (5, 6)]
        yield (lines[i].strip(), [int(h, 16) for h in lines[i + 2].split()],
               [s16(h) for h in lines[i + 4].split()], iq[0], iq[1])


def check_rtl_match(checks: Checks, n_cases: int = 200) -> None:
    """The model against the RTL itself: the testbench feeds real PICMUS windows
    to top.sv and logs the threshold and the 4 reported edge-bin powers. Same
    inputs through process_samples. The CORDIC IP is modelled as ideal, so a
    few one-step (3 dB) differences are expected."""
    import csv
    sets = ["experiments_contrast_speckle", "in_vivo_carotid_long"]
    if not all((RTL_DIR / f"sim_results/top_results_{d}.csv").exists() for d in sets):
        checks.record("pipeline: model vs RTL simulation", True, "skipped (no RTL results)")
        return
    # The CSVs in rtl/sim_results were simulated before the stage-1 rounding
    # fix (2026-11-26); switch to the default once they are regenerated.
    cfg = HardwareConfig(agc_peak=None, stage1_rtl_rounding=True)
    n = thr = eq = tot = 0
    for d in sets:
        rows = {(r["channel"], r["angle"], r["window"]): r
                for r in csv.DictReader(open(RTL_DIR / f"sim_results/top_results_{d}.csv"))}
        for j, (name, steps, w, i_q, q_q) in enumerate(
                _rtl_cases(RTL_DIR / f"simvectors/top_vectors_{d}.txt")):
            if j >= n_cases:
                break
            ang, rest = name.split("_ang")[1].split("_ch")
            r = rows.get(tuple([rest.split("_win")[0], ang, rest.split("_win")[1]]))
            if r is None:
                continue
            p = process_samples(i_q, q_q, w, (-np.asarray(steps)) % (1 << cfg.PHASE_WIDTH),
                                31.25e6, cfg).log_power
            n += 1
            thr += int(p.max()) - 30 == int(r["abs_threshold"])
            for side in ("left", "right"):
                for k in "12":
                    tot += 1
                    eq += int(p[int(r[f"act_f{k}_{side}"])]) == int(r[f"act_L{k}_{side}"])
    checks.record("pipeline: model vs RTL simulation", thr / n >= 0.99 and eq / tot >= 0.9,
                  f"{n} windows: threshold equal {100 * thr / n:.1f} %, reported powers "
                  f"equal {100 * eq / tot:.1f} % (rest: one 3 dB step, ideal CORDIC)")


def check_accumulator_headroom(checks: Checks, data, ref, n_lines: int = 40) -> None:
    """Q8.28 accumulator headroom vs window length, with the reference model's per-window
    scaling (Finding 6). Pass = no overflow; the margin is the number to watch."""
    bins = np.linspace(ref.f_lo - 0.5e6, ref.f_hi + 0.5e6, 24)
    rng = np.random.default_rng(3)
    for nperseg in (256, 512, 1024):
        if ref.start + nperseg > data.n_samples:
            continue
        x = _random_lines(data, ref.start, nperseg, n_lines, rng)
        for agc in (1.5, 0.25):
            cfg = HardwareConfig(agc_peak=agc)
            worst, ovf = 0, False
            for w in x:
                r = process_window(w, bins, data.fs, cfg)
                ovf |= r.overflowed
                worst = max(worst, int(np.abs(r.accum_re).max()),
                            int(np.abs(r.accum_im).max()))
            used = worst.bit_length()
            margin = (cfg.ACCUM_WIDTH - 1) - used
            checks.record(f"headroom: N={nperseg}, agc={agc}", not ovf,
                          f"peak |A| uses {used}/{cfg.ACCUM_WIDTH - 1} bits "
                          f"({margin} bit{'s' if margin != 1 else ''} margin)")


def check_argmax_stability(checks: Checks, data, ref, n_groups: int = 300,
                           m_win: int = 4) -> None:
    """How far the per-window argmax wanders across m_win successive frames.
    Diagnostic -- it decides fixed vs argmax-tracked PEAK slices."""
    cfg = HardwareConfig(agc_peak=None)
    rng = np.random.default_rng(55)
    for label, span in (("survey +/-5 sigma_eq", 5.0), ("cluster +/-1.5 sigma_eq", 1.5)):
        bins = np.linspace(ref.centre - span * ref.sigma_equiv,
                           ref.centre + span * ref.sigma_equiv, 24)
        spacing_mhz = float(bins[1] - bins[0]) / 1e6
        idx = []
        for _ in range(n_groups):
            g = picmus.draw_cycle_data(data, ref, n_windows=m_win, nperseg=256,
                                       n_channels=1, rng=rng, mode="frames")[0]
            idx.append([peak_report(process_window(w, bins, data.fs, cfg), 3).bin_idx[1]
                        for w in g])
        idx = np.array(idx)
        spread = float(np.mean(idx.max(axis=1) - idx.min(axis=1)))
        overlap = float(np.mean([
            len(set.intersection(*[set(range(max(0, c - 1), min(24, c + 2)))
                                   for c in row])) / 3.0
            for row in idx
        ]))
        checks.record(f"diagnostic: argmax wander, {label}", True,
                      f"spread {spread:.1f} bins = {spread * spacing_mhz:.2f} MHz over "
                      f"M={m_win} frames; slice overlap {100 * overlap:.0f} %")


# ---------------------------------------------------------------------------
# properties of the real data the synthetic model did not have
# ---------------------------------------------------------------------------

def check_band_limit(checks: Checks, data, ref) -> None:
    """Is the -30 dB edge set by the transducer or by the acquisition filter
    already in the PICMUS RF? Measures the spectral slope at each edge and how
    far below the threshold the spectrum is 0.5 MHz further out."""
    f, db = ref.f_hz, ref.psd_db
    parts = []
    for side, fe in (("left", ref.f_lo), ("right", ref.f_hi)):
        sgn = -1 if side == "left" else 1
        d_in = np.interp(fe - sgn * 0.1e6, f, db)
        d_out = np.interp(fe + sgn * 0.1e6, f, db)
        beyond = np.interp(fe + sgn * 0.5e6, f, db)
        parts.append(f"{side}: {abs(d_in - d_out) / 0.2:.0f} dB/MHz, "
                     f"{beyond:.0f} dB at +0.5 MHz out")
    checks.record("data: spectrum at the -30 dB edges", True,
                  "; ".join(parts) + "  (synthetic Gaussian: 34 dB/MHz)")


def check_depth_profile(checks: Checks, data) -> None:
    """Centre downshift and SNR versus depth, from the measured references."""
    rows = []
    for z in (1.0, 2.0, 3.0, 4.0, 5.0):
        s = data.sample_at(z)
        if s + 256 > data.n_samples - 512:
            break
        r = picmus.reference(data, s, 256, max_lines=2000)
        rows.append((z, r.centre, r.bw, r.snr_db))
    if len(rows) >= 2:
        z = np.array([r[0] for r in rows])
        c = np.array([r[1] for r in rows])
        rate = -np.polyfit(z, c, 1)[0] / 1e6
        detail = f"downshift {rate:.3f} MHz/cm (synthetic model: 0.203); " + ", ".join(
            f"{zz:g} cm: BW {bw/1e6:.2f} MHz, SNR>={snr:.0f} dB" for zz, _, bw, snr in rows)
    else:
        detail = "not enough depth in this dataset"
    checks.record("data: centre, bandwidth and SNR vs depth", True, detail)


def main() -> int:
    ap = argparse.ArgumentParser(description="Validation checks on PICMUS data")
    ap.add_argument("--dataset", default="contrast_speckle", choices=sorted(picmus.DATASETS))
    ap.add_argument("--depth", type=float, default=2.5, help="start depth [cm]")
    args = ap.parse_args()

    data = picmus.load(args.dataset)
    ref = picmus.reference(data, data.sample_at(args.depth), 256)

    checks = Checks()
    check_reference(checks, data, ref)
    check_speckle_statistics(checks, data, ref)
    check_log_averaging(checks, data, ref)
    check_conditioning(checks, ref)
    check_pipeline_edges(checks, data, ref)
    check_channels(checks, data, ref)
    check_frame_correlation(checks, data, ref)
    check_pipeline_headroom(checks, data, ref)
    check_rtl_match(checks)
    check_accumulator_headroom(checks, data, ref)
    check_argmax_stability(checks, data, ref)
    check_band_limit(checks, data, ref)
    check_depth_profile(checks, data)
    return 0 if checks.report() else 1


if __name__ == "__main__":
    raise SystemExit(main())
