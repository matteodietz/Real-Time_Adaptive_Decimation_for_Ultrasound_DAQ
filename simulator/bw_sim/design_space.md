# Design space: where we are (2026-11-15)

This file summarises what the harness covers and what is fixed, and lists every
assumption the algorithm makes about the signal. Sections 1–2 and the
2026-11-17 update are the history of how the design was narrowed down; the
current method, how to run it and the results are in the last three sections
(pseudocode, how to run, results).
Numbers are from the synthetic model (`synthetic_signal.py`: Gaussian band,
σ = 0.5 MHz, true −30 dB BW 3.717 MHz, fs = 31.25 MHz, ideal D = 8,
exponential per-bin scatter, 1000 seeds unless stated otherwise).

---

## 1. The axes

```
{m_ch} × {m_win} × {m_win_edge}                      averaging
× {cluster width} × {n_peak} × {peak_slice} × {peak_estimator}   frame 1: peak
× {threshold_drop} × {peak_update, n_center}         threshold
× {n_coarse, delta_f_coarse} × {delta_f_fine} × {fine_layout}    frames 2–3: bin layout
× {edge_slice} × {n_edge} × {early exit}             frames 2–3: edge detection (FPGA)
× {edge_estimator} × {edge_combine}                  frames 2–3: edge estimate (APU)
× {guard_frac}                                       output
```

Bold = current default. "Status" says how far each axis has been explored.

### Averaging

| axis | values | where | status |
|---|---|---|---|
| `m_ch` coherent channel averaging | **1**, 2, 4 | AFE `AVG_EN` + 1 FPGA adder | No effect in the synthetic model (it has no thermal-noise-per-channel model). Only matters on PICMUS. |
| `m_win` windows in frame 1 | 1, 2, **3**, 4 | APU (FPGA reports every window) | 2 is solid, 3 is very good. |
| `m_win_edge` windows per edge frame | **1**, 2, 3 | APU | The biggest single lever on the edges: alias 14.5 → 7.1 % from 1 → 3 (spine). |

### Frame 1: peak

| axis | values | where | status |
|---|---|---|---|
| cluster half-span `peak_half_span_hz` | **0.75 MHz** (heuristic, CLI `--peak-span`) | APU (bin placement) | Not swept. |
| `n_peak` bins reported | 3, 4, **5** | FPGA shift register | Swept on the old model only. |
| `peak_slice` | **fixed** (centre slice), argmax | FPGA | fixed wins (avg-then-max, Finding 3). |
| `peak_estimator` | argmax, **top2**, top3, offset | APU | top2 has ~0 bias, ±1.3–1.6 u spread. |
| averaging domain | **linear**, per bin index | APU | Fixed by design. |

### Threshold

| axis | values | where | status |
|---|---|---|---|
| `threshold_drop` | **30** | APU | Fixed by the spec. `abs_threshold = round(peak) − 30`. |
| `peak_update` + `n_center` (drift-guard slice in frames 2–3) | **none** / 0; ema, median / 3–6 | APU / FPGA | Pointless until multi-cycle tracking exists. |

### Frames 2–3: bin layout

| axis | values | where | status |
|---|---|---|---|
| frame 2 layout | **8-bin spine** over the band + 8 bins ±`delta_f_coarse` around each prior edge | APU | Fixed. |
| `delta_f_coarse` | **0.75 MHz** | APU | Not swept. |
| `delta_f_fine` | **0.25 MHz** | APU | Not swept. |
| `fine_layout` (frame 3) | **spine** (as frame 2), edges_only (12 + 12, no spine) | APU (+ start-index register) | edges_only ≥ spine everywhere tested (after the 2026-11-15 anchor fix). |

### Frames 2–3: edge detection (FPGA) and estimate (APU)

| axis | values | where | status |
|---|---|---|---|
| `edge_slice` | **crossing** (RTL), fixed | FPGA | crossing = your RTL. fixed is kept only for comparison. |
| early exit | **off**, permanently | FPGA | With it: −13 % bias, 80–92 % aliasing. Never reintroduce. |
| `edge_finder` / scan origin | **argmax** (+ anchor for edges_only); system = the system model's finders (start at the bin nearest 0 Hz, its tie rules) | FPGA | system is the default in `picmus_cycle.py`. |
| `n_edge` | **2**, 3–5 | FPGA shift register | 2 = the bracketing pair. |
| `edge_estimator` | **loglinear**, lsq | APU | lsq only differs for `n_edge` ≥ 3. |
| `edge_combine` | **interp_mean**, inv_dist | APU | Very close to each other. |
| fine frame has no crossing on a side | **keep frame 2's estimate** | APU | Removed 0.4–4 % failures. |

### Output

| axis | values | where | status |
|---|---|---|---|
| `guard_frac` | **0**, 0.05, 0.10, 0.15 | APU | Not re-run since the RTL edge method; needed on PICMUS (P8). |
| decimation | `D = floor(fs / (BW·(1+guard)))` | APU | Fixed. |

### Scenario knobs (what we test against, not design choices)

`snr_db` (peak-to-floor), `noise` (exponential / gaussian_db / none), `sigma`
(band width), `quantise`, `centre_offset_hz` (the APU's centre belief is
wrong by this much), `prior_err_left_hz` / `prior_err_right_hz` (the initial
edge guess for frame 2 is wrong by this much, + = outward; CLI `--prior-err`).

Tolerance measured so far (40 dB, m_win 3, m_win_edge 3): centre error up to
±0.5 MHz; edge guess from −0.6 MHz (both edges too narrow) to beyond +2 MHz
(too wide), and any one-sided error tested (−1.25 … +2 MHz). See CLAUDE.md.

### Where the defaults stand (40 dB, guard 0)

| config | final BW error | alias | notes |
|---|---|---|---|
| m_win 3, m_win_edge 1, spine | −1.8 ± 4.7 % | 14.5 % | |
| m_win 2, m_win_edge 2, spine | −1.9 ± 4.1 % | 12.7 % | |
| m_win 3, m_win_edge 3, spine | −1.3 ± 3.5 % | 7.1 % | |
| m_win 3, m_win_edge 2, edges_only | −0.7 ± 3.6 % | 5.0 % | |
| m_win 3, m_win_edge 3, edges_only | −0.5 ± 3.5 % | 3.0 % | ≈ full-PSD quality |

Aliasing here is spread, not bias: the true BW sits only 5 % below fs/8, so
small underestimates flip D from 8 to 9. A `guard_frac` of ~0.05–0.10 would
remove most of it; quote `alias_pct` together with that margin.

---

## 2. What the algorithm assumes about the signal

The **synthetic model** is Gaussian. That is the test signal, not an
assumption of the algorithm. The algorithm's own assumptions:

| component | assumes | shape-free? |
|---|---|---|
| top2 of the averaged fixed slice | The peak lies within the 5 centre bins (±130 kHz of where the APU put the cluster). | Yes, but location-dependent. |
| `peak_estimator = offset` (not default) | Exponential bin statistics (the noise law, not the spectrum shape). | Yes |
| −30 dB relative threshold | Nothing (it is the definition). | Yes |
| per-window crossing scan, no early exit | The spectrum is below the threshold at both ends of the bin set. | Yes |
| log-linear interpolation inside a pair | The spectrum is locally straight in dB between two adjacent bins (45–214 kHz apart). | Yes (local only) |
| interp_mean / inv_dist | Nothing. | Yes |
| frame-2 bracket placement | An initial edge guess, = truth + `prior_err_*` (configurable). Frames 2–3 must recover from its error. | Guess (error swept) |
| spine span (1.15 × guessed half-width) | The same guess: a too-narrow guess on both sides shrinks the spine and frame 2 fails beyond ~−0.6 MHz. | Guess (limits tolerance) |
| cluster half-span (`peak_half_span_hz`) | A configured heuristic, no signal property. | Yes |
| one `centre_est` for both the peak cluster and the spine | The peak sits at the middle of the band (true for a symmetric band). | No: symmetry |

Nothing in the algorithm assumes a Gaussian shape. What it does rely on
is a prior: where the peak is (±0.5 MHz is tolerated) and an initial edge guess for frame 2 (tolerated from
−0.6 MHz to beyond +2 MHz; the lower limit comes from the spine shrinking with
the guess).

---

## 3. Open

* The spine span follows the edge guess, which caps how narrow a guess
  frame 2 survives (~−0.6 MHz). Test a spine span independent of the guess
  (e.g. the widest band the system must handle).
* No asymmetric spectrum in the synthetic model yet.
* `guard_frac` vs aliasing has not been re-run with the RTL edge method.
* PICMUS (`picmus_cycle.py`, first results in CLAUDE.md): 2.5–3× the
  synthetic spread; truth ill-conditioned / on the decimation grid for the
  default depths. Pick depths and window counts where the truth is
  well-conditioned before drawing conclusions.

---

## Update 2026-11-17: system-only priors, full frame-1 report

* Frame 1: 24 bins evenly over 0 Hz ± `peak_half_span_hz` (default 1.5 MHz).
  0 Hz = the demodulation frequency, a system choice; no signal centre is used.
* Frame 2 starting edges: ± `bw_nominal_hz`/2 around 0 (default 4.0 MHz), plus
  optional extra error `prior_err_left/right_hz`, `centre_offset_hz`.
* Frame-1 report: `peak_slice="all"` = every bin, every window. APU: linear
  per-bin mean over the m_win windows, then top-k mean (`peak_estimator="topk"`,
  `peak_k`, default 3). `fixed` (n_peak centre slice) and `argmax` remain as options.
* Edge truth/scoring on PICMUS: per cycle (`picmus_cycle.cycle_truth`), with the
  split `thr_err` (peak side) / `edge_err` (refinement at the APU's own threshold).

Interface payload per window (8-bit power, 5-bit index for 24 bins):

| frame | sent | bits |
|---|---|---|
| 1, `all` (default) | 24 powers | 192 |
| 1, `fixed` slice | n_peak powers | 8·n_peak |
| 2, 3 | 2 edges × (2 powers + 2 indices) | 52 (42 with one index per adjacent pair) |

## Update 2026-11-19: FFT equivalence, frozen defaults

The claim is equivalence with a full-FFT estimator, not optimality. The
reference is `fft_baseline.fft_estimate`. It sees the same windows and the
same quantiser and applies the same rule on the N-point grid. Frames 2 and 3
now report all 24 bins per window (`edge_slice="all"`), and the APU averages
per bin and then takes the outermost crossings. Defaults are frozen:
edges_only, `m_win_edge=3`, top-3 peak, span 1.5 MHz, `bw_nom` 4 MHz.
`--compare` adds the RTL per-window crossing rule as a comparison row.
Results are in CLAUDE.md.

CLI of `synth_cycle` / `picmus_cycle`:

| group | flags |
|---|---|
| signal | `--snr --noise --sigma --sigma-db --no-quantise` (synthetic) / `--dataset --depth --nperseg --nperseg-fine --m-ch --stride` (PICMUS) |
| method | `--m-win --m-win-edge --peak-k --peak-span --bw-nom` |
| robustness | `--offset --prior-err` |
| run | `--seeds --compare --plot --seed --save` |

---

## Pseudocode (current, frozen defaults)

All three frames work the same way: the FPGA measures 24 bins per window and
sends all of them; the APU averages each bin over the frame's windows and
applies the same rule a full FFT would. Only where the bins are placed changes
from frame to frame.

```
constants   N_BINS = 24, N = 256 samples (periodic Hann), fs = 31.25 MHz, DROP = 30
parameters  m_win = 3, m_win_edge = 3, k = 3, span = 1.5 MHz, bw_nom = 4 MHz
system      fixed AFE gain (no per-window AGC)

══ AFE + FPGA input: channel averaging (optional, m_ch) ════════════════════════════
[opt] m_ch = 1:  x = one element                   (no averaging)
[opt] m_ch = 2:  AVG_EN = 1                        # the AFE averages each pair of
                                                   # adjacent elements, free (PICMUS runs)
[opt] m_ch = 4:  x = (pair_a + pair_b) >> 1        # + one FPGA adder on two AVG_EN streams
# coherent (IQ) averaging: lowers thermal noise (+3 dB SNR per doubling of m_ch), not
# speckle. Helps at depth / low SNR, does little at high SNR. Beyond 4 it starts to
# act as a receive beam (narrower acceptance angle).

══ FPGA, every window of every frame (existing core, no BRAM) ═══════════════════════
P[i] = 3 · floor(log2 |SDFT(x · hann, f[i])|²)          i = 0..23, 8-bit units
send P[0..23]                                           24 × 8 bit = 192 bit / window
# P is a log power: P = 3·log2(power), so 1 unit ≈ 1 dB and power = 2^(P/3)

══ APU, between frames ═════════════════════════════════════════════════════════════
average(f, M):                       # one frame: program the 24 bins f, receive M
                                     # windows (M = m_win or m_win_edge), average per bin
    write freq_steps = f                                # FPGA now measures at f[0..23]
    for w = 1..M:
        P_w[0..23] = receive()                          # window w, log units (see FPGA)
        L_w[i]     = 2^(P_w[i] / 3)                     # back to linear power
    L[i] = (L_1[i] + L_2[i] + ... + L_M[i]) / M         # mean linear power of bin i
    return A[i] = 3 · log2(L[i])                        # back to log units, i = 0..23

outer_crossings(f, A, thr, split):   # each side only looks at its own bins
    left : i = lowest bin below split with A[i] >= thr
           none if there is no such bin or i is the side's first bin
           else e_L = log-linear interpolation of thr between bins i-1 and i
    right: mirrored (highest bin above split with A[i] >= thr, and bin i+1)

── frame 1: peak ──
f1  = 24 bins evenly over 0 ± span                      # 0 Hz = demodulation frequency
A1   = average(f1, m_win)
top  = the k largest values of 2^(A1[i]/3)              # k = 3 bins, linear power
peak = 3 · log2( mean(top) )                            # peak level, log units
thr  = round(peak) − DROP                               # used unchanged in frames 2-3

── frame 2: coarse edges ──
e_L, e_R = −bw_nom/2, +bw_nom/2                         # nominal band, no signal prior
f2 = 8 bins over 0 ± 1.15 · max(|e_L|, |e_R|)            # spine
   ∪ 8 bins over e_L ± 0.75 MHz  ∪  8 bins over e_R ± 0.75 MHz
A2 = average(f2, m_win_edge)
e_L, e_R = outer_crossings(f2, A2, thr, split = (e_L + e_R)/2)
if a side has no crossing: the cycle fails

── frame 3: fine edges ──
f3 = 12 bins over e_L ± 0.25 MHz  ∪  12 bins over e_R ± 0.25 MHz
A3 = average(f3, m_win_edge)
e_L', e_R' = outer_crossings(f3, A3, thr, split = (e_L + e_R)/2)
a side with no crossing keeps its frame-2 value

── output ──
B = e_R − e_L ;  D = floor(fs / B)                       # round down: rounding up aliases
next cycle starts again at frame 1 (no tracking across cycles)
```

The FFT reference (`fft_baseline.fft_estimate`) is the same code with `f` =
the 256-point grid: same quantiser, same per-bin mean, same top-k peak, same
threshold, same `outer_crossings` (no split). Frame-matched: peak from frame
1's windows, edges from frame 3's. Equal data: one mean over all the cycle's
windows.

What this needs from the RTL: report all 24 bins every window in every frame
(already done for frame 1). The threshold, the edge search and the
interpolation all run on the APU, so the FPGA's edge detector and an external
threshold register are not used.

---

## How to run

From `thesis/simulator/` (the parent of `bw_sim/`). Every command takes `-h`.
Add `--save DIR` to any plot command to write a PNG instead of opening a
window.

**Statistics (the result tables below).** Each summary runs `m_win_edge` 1, 2,
3 and prints BW / FFT BW − 1 (mean, sd, 5th percentile) and the share of
cycles whose D is equal to / larger than / smaller than the FFT's.
`--compare` adds the RTL per-window crossing rule as a comparison row.

```bash
python -m bw_sim.validate                                        # 27 checks first

# PICMUS (default depth 0.5 cm, m_ch 2, m_win 3)
python -m bw_sim.picmus_cycle --dataset carotid_cross    --seeds 200 --compare
python -m bw_sim.picmus_cycle --dataset carotid_long     --seeds 200 --compare
python -m bw_sim.picmus_cycle --dataset contrast_speckle --seeds 200 --compare

# synthetic (Gaussian band, sigma 0.5 MHz, 40 dB peak-to-floor)
python -m bw_sim.synth_cycle --seeds 1000 --compare
python -m bw_sim.synth_cycle --seeds 1000 --snr 35
```

**One cycle, plotted.** Without `--compact`: every window of every frame plus
the averaged panel per frame. With `--compact`: only the three averaged panels.

```bash
# PICMUS
python -m bw_sim.picmus_cycle --plot --dataset carotid_long --seed 3 --m-win 2 --m-win-edge 2
python -m bw_sim.picmus_cycle --plot --dataset carotid_long --seed 3 --m-win 2 --m-win-edge 2 --compact
python -m bw_sim.picmus_cycle --plot --dataset carotid_cross --seed 0 --nperseg-fine 512   # longer frame-3 window

# cycles on given transmits / depths of one element pair, one compact row each
python -m bw_sim.picmus_cycle --dataset carotid_long --sequence 0 9 72
python -m bw_sim.picmus_cycle --dataset carotid_long --sequence 0 36 72 --sequence-depths 0.5 2.5

# synthetic
python -m bw_sim.synth_cycle --plot --seed 0 --m-win 2 --m-win-edge 2
python -m bw_sim.synth_cycle --plot --seed 0 --m-win 2 --m-win-edge 2 --compact
python -m bw_sim.synth_cycle --plot --snr 35 --sigma 0.8 --noise gaussian_db

# robustness: extra error on top of the system priors (both scripts)
python -m bw_sim.synth_cycle --plot --offset 0.5              # centre off by 0.5 MHz
python -m bw_sim.synth_cycle --plot --bw-nom 3.0              # nominal band 3 MHz
python -m bw_sim.synth_cycle --plot --prior-err -0.5 1.0      # left edge guess inward, right outward
```

**Adaptation (independent cycles on a changing spectrum).** A timeline of the
estimated BW against the FFT, then compact rows for the cycles in `--show`.

```bash
# synthetic drift: band sigma (and optionally centre) changes linearly over the cycles
python -m bw_sim.adapt drift
python -m bw_sim.adapt drift --sigma 0.8 0.25 --centre 0 0.6 --cycles 40 --show 0 20 39

# PICMUS datasets back to back (cycle k on transmits 3k..3k+2, max 25 per dataset)
python -m bw_sim.adapt chain
python -m bw_sim.adapt chain --chain contrast_speckle carotid_long resolution_distortion
python -m bw_sim.adapt chain --cycles 25 --depth 1.0 --element 40 --show 0 25
```

---

## Results (2026-11-19, frozen defaults)

m_win = 3, edges_only, k = 3, span 1.5 MHz, bw_nom 4 MHz, guard 0. "D equal /
larger / smaller" compares the sparse method's decimation factor with the
FFT reference's; *larger* is the only risky case (the sparse method would
alias where the FFT would not). Failed cycles count as *larger*.

**PICMUS, 0.5 cm, m_ch 2, 200 seeds. Reference: frame-matched FFT** (same
windows as the sparse method).

| dataset | m_win_edge | BW vs FFT | 5th pct | D equal | D larger | D smaller | equal-data FFT: BW, D equal |
|---|---|---|---|---|---|---|---|
| carotid_cross | 1 | +0.4 ± 2.9 % | −4.7 % | 87.0 % | 2.5 % | 10.5 % | −2.6 ± 6.6 %, 75.0 % |
| | 2 | +0.4 ± 1.2 % | −0.8 % | **97.5 %** | 0.5 % | 2.0 % | +0.5 ± 1.9 %, 89.5 % |
| | 3 | +0.4 ± 1.2 % | −0.8 % | **97.0 %** | 1.0 % | 2.0 % | −0.2 ± 1.6 %, 91.5 % |
| carotid_long | 1 | −0.2 ± 6.4 % | −9.7 % | 79.5 % | 12.5 % | 8.0 % | −11.0 ± 11.6 %, 47.0 % |
| | 2 | +0.1 ± 3.7 % | −6.4 % | 87.0 % | 7.5 % | 5.5 % | −4.3 ± 6.9 %, 75.5 % |
| | 3 | +0.3 ± 1.9 % | −0.8 % | **96.5 %** | 1.5 % | 2.0 % | −0.5 ± 2.1 %, 92.5 % |
| contrast_speckle | 1 | −0.0 ± 7.2 % | −12.9 % | 73.0 % | 15.0 % | 12.0 % | +1.9 ± 8.9 %, 60.0 % |
| | 2 | −0.4 ± 7.0 % | −14.3 % | 69.5 % | 16.0 % | 14.5 % | +0.4 ± 6.6 %, 74.5 % |
| | 3 | +0.3 ± 7.1 % | −14.2 % | 71.5 % | 13.5 % | 15.0 % | −1.1 ± 6.1 %, 72.0 % |

carotid_long, m_win_edge 1: 3 % of cycles failed (frame 2 found no crossing).
contrast_speckle has no bias, only spread (larger ≈ smaller): its −30 dB
level sits next to a −33 dB side lobe, so small level differences move the
edge a lot.

**The same, with the RTL per-window crossing rule** (`--compare`: per window
the bracketing pair, crossings averaged in frequency). This is why frames 2–3
now report all bins:

| dataset | m_win_edge | BW vs frame-matched FFT | D equal | D larger |
|---|---|---|---|---|
| carotid_cross | 2 / 3 | −2.5 ± 3.9 % / −5.1 ± 5.2 % | 84.0 / 69.5 % | 15.5 / 30.5 % |
| carotid_long | 2 / 3 | −5.9 ± 7.5 % / −6.6 ± 6.8 % | 58.0 / 69.0 % | 39.5 / 31.0 % |
| contrast_speckle | 2 / 3 | −2.4 ± 9.6 % / −2.2 ± 7.3 % | 56.5 / 54.5 % | 31.0 / 34.5 % |

**Synthetic, 40 dB peak-to-floor, sigma 0.5 MHz (true BW 3.717 MHz, ideal
D = 8), 1000 seeds. Reference: equal-data FFT.** (The frame-matched FFT is not
a fair reference here: the model's bins are independent per 1 kHz, so sparse
and FFT bins at different frequencies see independent scatter.)

| rule | m_win_edge | BW vs FFT | D equal | D larger |
|---|---|---|---|---|
| all bins (default) | 1 | +1.3 ± 5.2 % | 78.7 % | 9.0 % |
| | 2 | +0.5 ± 4.1 % | 90.9 % | 4.3 % |
| | 3 | +0.2 ± 3.6 % | **94.6 %** | 2.4 % |
| RTL crossing | 1 | +1.8 ± 4.9 % | 81.7 % | 5.7 % |
| | 2 | +1.5 ± 4.0 % | 92.3 % | 3.0 % |
| | 3 | +1.2 ± 3.6 % | 94.8 % | 1.2 % |

**Adaptation demos (one run each, seed 0, m_win_edge 3).**

| scenario | spectrum | D range | D equal to the reference |
|---|---|---|---|
| `adapt drift` | sigma 0.7 → 0.3 MHz over 30 cycles (BW 5.2 → 2.2 MHz) | 6 → 13 | 80 % (misses at the D steps) |
| `adapt chain` | contrast_speckle → carotid_long, 12 + 12 cycles, 0.5 cm, elements 63–64 | 10/9/8 → 7 | 88 % |

These are 200-seed (PICMUS) and 1000-seed (synthetic) first passes; confirm
the headline rows at ≥ 1000 seeds before quoting.
