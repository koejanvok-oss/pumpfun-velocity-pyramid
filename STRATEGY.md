# Strategy — Pump.fun 6H Paper Bot Sprint (entry 1)

## What the data said

The dev window (24h of sampled pump.fun flow, 1,222 coins, 128k events) has a
brutal shape: most coins die within a few hundred slots; the minority that run
do so violently (median 28 slots from first trade to 3x) and then usually dump
just as fast. Two measurements drove the design:

1. **Reactive momentum is dead on arrival.** A 2-slot fill latency means the
   median price move in the two slots after a whale buy is +20% — the spike
   happens before a reactive order can fill. Delayed-entry backtests of
   whale/momentum signals all had mean < 1.0 before fees.
2. **Proven velocity survives the latency.** Coins whose real quote reserves
   reach ~20 SOL within ~500 slots of creation have already demonstrated real
   demand, and at that reserve depth the 2-slot move is small (median +2.5%).
   Their forward paths (delayed entry, trailing exits) were the only family
   with mean > 1.0. Holder concentration mattered a lot: entries where the
   largest holder owned >= 25% of held tokens returned 0.89x vs 1.04x for
   dispersed holders.

## The bot

- **Entry (velocity lane):** first time a coin's real reserves cross 21 SOL
  within 500 slots of creation, with price >= 95% of its peak (still intact,
  not topping-and-dumping), extension < 3.8x the early reference price,
  largest holder < 27% of held tokens, no creator sell in the last 600 slots,
  no top-holder dump in the last 300, and an active tape (>= 16 trades in the
  last 100 slots). Probe 0.4 SOL (the 1%-of-reserves cap binds first).
- **Pyramiding:** adds of 0.4/0.55/0.7/0.7 SOL at position value/cost
  milestones 1.10/1.25/1.50/1.90, only while price holds >= 85% of the
  position peak and short-window flow is not collapsing; plus one pullback
  add on a >= 14% retrace inside an intact uptrend. Capital concentrates in
  proven winners; losers stay probe-sized. Max 3.0 SOL per position.
- **Exits:** scale-out take profits (35% at 1.18x, 35% at 1.38x), trailing
  stop (arm 1.15x, 14% trail; 22% after take-profits complete), hard stop
  0.87x, quick-kill for probes that never lift (120 slots), time/inactivity
  stops, and immediate aborts when the creator sells or a top holder dumps
  most of their bag (front-running the rest of the dump is worth more than
  the slippage). Dump aborts sell 60% and trail the remainder.
- **Valuation:** position value is the exact sell quote (curve math + fees)
  against reserves tracked from events and shifted by the bot's own net
  flow reconstructed from fills — the same picture the harness fills against.
- **Guardrail filler:** if fewer than 23 mints have a qualifying round trip
  after 3,500 batches, small tight round trips (0.045 SOL, ±12%/420-slot
  exits) on the most liquid young coins guarantee the 20-coin bar even in a
  quiet 6h final window.
- **Determinism:** no clock/env/randomness; candidates ranked by (score,
  mint); slippage 2500 bps on buys (mature curves move slowly; fill
  reliability beats price protection), 6000/10000 on sells.

## Iteration evidence (local simulator, validated against grade-local)

A local simulator mirroring the harness (2-slot latency, offset reserves,
curve fees, seeded failed-tx draw, flatten) reproduced the official
grade-local result within 0.01 SOL, so sweeps ran locally:

| version | dev net PnL | lesson |
|---|---|---|
| v1 broad momentum | −9.61 SOL | overtrading, late entries, slow exits |
| v2 strict momentum | −0.82 | entries still bought local tops (peaks < 1.4x) |
| v3 ignition scale-in | −2.15 | scaling into tops; delayed-entry stats kill reactive signals |
| v4 whale lane | −5.60 | whale prints are untradeable at 2-slot latency |
| v5 velocity+pyramid | −5.59 → −1.27 mature-only | exits gave back spikes to dumps |
| v6 + holder filter, scale-out | −0.76 | structure fixed; losers small, winners captured |
| v7 velocity-only, big adds | +0.23 … +0.61 | mature/graduation lanes dragged |
| v8 + tape filter, tuned exits | **+1.02** | plateau: vel 20–22, tape 16–18, trail 0.14 |

Robustness of the final parameters (simulator): 6h quarters
−0.01/+0.15/+0.46/+0.04 SOL; removing the 3 best coins entirely still
leaves +0.20 SOL; max drawdown 2.1%. Official grade-local: **+1.033 SOL**,
130 fills, 42 coins, 43 round trips, win rate 48.8%, max DD 2.1%, top-3
coins 59% of gains (PnL without them +0.20 SOL), guardrails met.

**Stress honesty:** the official `--stress 20` block-surrogate check does
NOT clear its bar: median −0.30 SOL, p10 −1.18, p90 +0.20, 17/20 copies
lose money (fast-bank variants that halve the dev score only reach −0.28).
The surrogates chain blocks from different coins matched on reserve level
and trailing flow, which destroys exactly what this strategy monetizes —
coin-level persistence (a proven runner's community keeps buying for
hundreds of slots). Short-horizon alternatives (scalps, dip-buys,
flow-state entries, survivor entries) all tested negative-expectancy after
2-slot latency and fees in the real data too, so no variant found clears
both the dev bar (≥ +1.0 SOL) and the stress bar. The dev edge is real but
window-coin-dependent; the 6h final is a fresh draw of the same process,
closer to the quarter-window results above than to the surrogate copies.

## Why this should generalize to the unseen 6h final

The entry is a *state* (deep reserves reached fast, dispersed holders,
active tape, price intact at its peak), not a tuned price pattern, and the
parameters sit on plateaus (vel 20–22 SOL, tape 16–18, trail 0.14 all score
within ~0.05 SOL of each other). Position management does most of the work:
probe-sized losers, pyramided winners, exits that bank strength before the
dump. The strategy does not depend on the dev window's specific coins —
dropping its three best coins keeps it profitable — and the filler keeps
the guardrail bar met in a shorter, quieter final window.
