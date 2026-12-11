# Strategy — Sharpest Sprint

Paper portfolio: 10 SOL. Harness caps: at most 5 open positions, each buy at
most 1% of the curve's real SOL reserve, 2-slot latency, ~1.25% curve fees per
side plus a fixed tx fee per order. Guardrail: a round trip of at least
0.01 SOL on at least 20 coins, max drawdown at most 50%. Ranking is net PnL,
and only a positive net PnL can take a paid place.

## What the tape taught us

Backtesting an approximate replay over the kit's dev dataset (four separate
6-hour windows) showed the naive momentum approach — buy proven launches at
0.035–0.09 SOL, hold for +28% — losing 0.08–0.44 SOL per window. Fresh
pump.fun curves gap down faster than a wide stop can react, and round-trip
fees (~3%) eat small edges. What survived the sweep:

- **Minimum viable stakes.** 0.012 SOL base (just above the 0.01 guardrail),
  0.02 SOL only for the strongest tape, 0.035 SOL hard per-coin ceiling
  including one add. Losing less is the main edge available; sizing up was
  strictly worse in every window.
- **Proven demand only.** Entry needs several distinct non-creator buyers
  (6–8 depending on pacing tier), buy volume at least 3–4x sell volume,
  positive recent net flow, creator not sold and not holding too much of the
  float, no prior dump over 18% of reserve, run-up from create price between
  +3% and roughly +80–100%, real reserve at least 1.2 SOL so the 1% cap
  permits a guardrail-sized order.
- **Fast layered exits.** Bank 80% at +10% net, full exit at +90%, hard stop
  at -5%, trailing stop armed at +8% exiting 6% under the peak, immediate exit
  on creator sell or strong flow reversal, leave stale coins (no trade for
  ~24 s) and anything not working after ~80 s.
- **Guardrail pacing.** A pace target of 24 round trips over the window sets
  the entry tier: strict when ahead, relaxed only when behind, with a
  late-window urgency tier so the 20-coin bar is never missed for selectivity.
  No fresh entries in the last 7% of the window; flatten before the end.

## Local validation (approximate replay, not the grader)

Four 6-hour windows from the kit dev dataset, simulated fills with 2-slot
latency, 1.25% fees per side and the harness caps:

| window | net PnL (SOL) | round trips |
|---|---|---|
| 0–6 h | +0.0073 | 23 |
| 6–12 h | -0.0216 | 22 |
| 12–18 h | +0.0049 | 20 |
| 18–24 h | -0.0184 | 26 |

Roughly breakeven with the guardrail cleared in every window — an honest
result for this market; the design goal is to be in the small set of entries
that can finish above zero rather than to chase multiples that the fees and
gap risk take back.

Deterministic: no clock, no randomness, no network. `vendor/makefun_bot.py`
is the unmodified protocol shim from the competition kit SDK.
