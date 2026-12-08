"""Velocity-pyramid bot for pumpfun-replay/v2 (Pump.fun 6H Paper Bot Sprint).

Design (written from the dev dataset's shape, see STRATEGY.md):
- Reactive momentum cannot survive the 2-slot fill latency: the median move
  in the two slots after a whale buy is +20%, so reactive entries fill after
  the spike. What survives is *proven velocity*: a young coin whose real
  quote reserves reach ~21 SOL within 500 slots of creation has demonstrated
  real demand, and at that depth the latency cost is small. The bot enters
  at that crossing when the coin is still intact (price >= 95% of peak,
  active tape, dispersed holders, creator not selling).
- Positions start as probes and pyramid only into proven strength (adds at
  value/cost milestones, plus one pullback add inside an intact uptrend),
  so capital concentrates in winners while losers stay small.
- Exits bank strength before the dump: scale-out take profits, a trailing
  stop off peak position value, a hard stop, quick-kills for probes that
  never lift, and immediate aborts when the creator or a top holder dumps.
  Position value is the exact sell quote against event-tracked reserves
  shifted by the bot's own net flow (reconstructed from fills), mirroring
  how the harness fills orders.
- A guardrail filler guarantees >= 20 qualifying round trips even if the
  main lane stays quiet in a 6h window.
- Deterministic: no clock, no environment, no randomness; candidates are
  ranked by (score, mint) so ties break identically every run.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAM = makefun_bot.LAMPORTS_PER_SOL

PARAMS = {
    # --- entry lane A: velocity (rq crosses milestones fast after create) ---
    "vel_rq": 21.0,           # first SOL milestone
    "vel_slots": 500,         # reached within this many slots of create
    "vel_probe": 0.4,         # SOL initial probe
    "vel_steps": (),          # later milestones re-arm the lane (next legs)
    "vel_accel_min": 0.0,     # rq gained (SOL) over last 60 slots at entry (0 = off)
    "reentry": 1,             # re-enter proven winners making new highs
    "arm_slots": 0,           # two-stage entry: wait this long for a new high after cross (0 = off)
    "survive_slots": 0,       # enter only if coin survives this long after cross (0 = off)
    "survive_rq": 18.0,       # rq must still be at least this at survivor entry
    "tape_min": 16,           # trades in last 100 slots required at vel entry (0 = off)
    "flow300_min": 0.0,       # buy share over last 300 slots at entry (0 = off)
    "flow_exit_share": 0.0,   # exit when sell share over 40 slots >= this (0 = off)
    "trail_frac_late": 0.22,  # trail after TP steps complete
    "dump_frac": 0.6,         # fraction sold on a dump abort
    # --- entry lane B: mature sustained (off by default: it dragged in sweeps) ---
    "mat_rq": 999.0,
    "mat_age_min": 400,
    "mat_trades_win": 400,
    "mat_trades_min": 18,
    "mat_probe": 0.12,
    # --- entry lane C: graduation run (covered by vel_steps; off by default) ---
    "grad_rq": 999.0,
    "grad_probe": 0.3,
    "flow_share_min": 0.0,    # buy share over last 100 slots at entry (0 = off)
    # --- shared entry filters ---
    "near_peak": 0.95,        # price >= near_peak * peak price
    "ext_max": 3.8,           # skip if price already this x the early reference
    "creator_sell_block": 600,  # slots a creator sell blocks entry
    "entry_gap": 25,          # min slots between new entries
    # --- sizing: milestone adds only into proven winners ---
    "min_cap": 0.02,          # skip if the order cap is below this (SOL)
    "max_pos_cost": 3.0,      # SOL per position
    "add_steps": ((1.1, 0.4), (1.25, 0.55), (1.5, 0.7), (1.9, 0.7)),
    "add_gap": 24,
    "cash_reserve": 0.25,     # SOL kept back for fees
    # --- exits: scale out into strength, trail the rest ---
    "tp_steps": ((1.18, 0.35), (1.38, 0.35)),
    "trail_arm": 1.15,        # trailing stop arms above this peak ratio
    "trail_frac": 0.14,       # exit when value <= peak * (1 - frac)
    "hard_stop": 0.87,
    "top_holder_max": 0.27,   # entry filter: largest holder share of held tokens
    "pb_add_drop": 0.86,      # pullback add: price vs position peak price
    "pb_add_size": 0.2,
    "qk_slots": 120,          # quick-kill: probe that never lifted
    "qk_peak": 1.07,
    "qk_ratio": 0.98,
    "qk2_slots": 450,
    "qk2_ratio": 1.0,
    "time_stop": 2600,
    "inactive_slots": 400,
    "dump_drop": 0.88,        # price vs entry-peak price
    "dump_sell_share": 0.6,
    # --- re-entry / filler ---
    "cooldown": 400,
    "max_entries_mint": 2,
    "filler_seq": 3500,       # batches before the filler arms
    "filler_target": 23,      # qualifying mints wanted
    "filler_size": 0.045,
    "filler_hold": 420,
    # --- slippage (bps) ---
    "buy_slip": 2500,
    "sell_slip": 6000,
    "panic_slip": 10000,
}


class Coin:
    __slots__ = (
        "mint", "created", "creator", "hist", "flow", "peak", "last_trade",
        "n_trades", "creator_sold", "ref_price", "first_seen", "res",
        "whale_slot", "whale_size", "ig_done", "vel_done", "mat_done",
        "holders", "holders_total", "top_sold_slot", "vel_step",
        "arm_slot", "arm_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = None
        self.creator = None
        self.hist = []        # (slot, price, rq_sol)
        self.flow = []        # (slot, signed_sol, user)
        self.peak = 0.0
        self.last_trade = slot
        self.n_trades = 0
        self.creator_sold = -10**9
        self.ref_price = None  # price when rq first reached 1 SOL
        self.first_seen = slot
        self.res = None       # latest recorded reserves (vq, vt, rq, rt)
        self.whale_slot = -10**9
        self.whale_size = 0.0
        self.ig_done = False
        self.vel_done = False
        self.mat_done = False
        self.vel_step = 0
        self.arm_slot = -10**9
        self.arm_price = 0.0
        self.holders = {}       # user -> net tokens held (from recorded trades)
        self.holders_total = 0  # sum of positive balances
        self.top_sold_slot = -10**9  # a top holder dumped most of their bag


class Pos:
    __slots__ = ("entry_slot", "peak_ratio", "peak_price", "adds", "last_add",
                 "tp_done", "filler", "entries", "target", "ignition", "pb_done")

    def __init__(self, slot, price, filler, entries, target=0.0, ignition=False):
        self.entry_slot = slot
        self.peak_ratio = 1.0
        self.peak_price = price
        self.adds = 0
        self.last_add = slot
        self.tp_done = 0
        self.filler = filler
        self.entries = entries
        self.target = target
        self.ignition = ignition
        self.pb_done = False


class Strategy:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.coins = {}
        self.pos = {}          # mint -> Pos (mirrors state.positions)
        self.offset = {}       # mint -> [quote_in_net, tokens_out_net]
        self.bought_mints = set()   # mints with a filled buy >= 0.01 SOL
        self.exited_at = {}    # mint -> slot of last full exit
        self.entries = {}      # mint -> entries so far
        self.last_entry_slot = -10**9
        self.pending_entry = {}  # mint -> (target_sol, ignition)
        self.won = {}            # mint -> exit price of a proven winning trip

    # ---------- helpers ----------

    def _coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    @staticmethod
    def _price(curve):
        if curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    def _reserves(self, state, mint):
        """Recorded reserves (tracked from events) shifted by my own net flow.

        state.curves mixes recorded reserves (after trades) with offset-shifted
        marks, so valuing off it double-counts my impact on quiet batches.
        My own event-tracked reserves plus my fill-reconstructed offset is the
        consistent picture of what a fill would meet.
        """
        coin = self.coins.get(mint)
        if coin is not None and coin.res is not None:
            vq, vt, rq, rt = coin.res
        else:
            c = state.curves.get(mint)
            if c is None:
                return None
            return (c.virtual_quote_reserves, c.virtual_token_reserves,
                    c.real_quote_reserves, c.real_token_reserves)
        off = self.offset.get(mint)
        if off:
            q, t = off
            vq += q
            rq += q
            vt -= t
            rt -= t
            rq = max(rq, 0)
            rt = max(rt, 0)
            if vt <= 0 or vq <= 0:
                return coin.res
        return vq, vt, rq, rt

    def _sell_proceeds(self, state, mint, tokens):
        r = self._reserves(state, mint)
        if r is None or tokens <= 0:
            return 0
        vq, vt, rq, _rt = r
        q = (tokens * vq) // (vt + tokens)
        if q > rq:
            q = rq
        fee = -(-q * 95 // 10000)
        cfee = -(-q * 30 // 10000)
        return q - fee - cfee

    def _ratio(self, state, mint):
        hold = state.positions.get(mint)
        if hold is None or hold.cost_lamports <= 0:
            return 0.0
        return self._sell_proceeds(state, mint, hold.token_amount) / hold.cost_lamports

    @staticmethod
    def _top_holder_share(c):
        if c is None or c.holders_total <= 0:
            return 1.0
        top = 0
        for v in c.holders.values():
            if v > top:
                top = v
        return top / c.holders_total

    @staticmethod
    def _flow_share(c, slot, win):
        """Buy share of SOL flow over the last `win` slots (None if no flow)."""
        buy = 0.0
        sell = 0.0
        for s, sol, _u in reversed(c.flow):
            if s <= slot - win:
                break
            if sol >= 0:
                buy += sol
            else:
                sell -= sol
        total = buy + sell
        return buy / total if total > 0 else None

    @staticmethod
    def _window(c, slot, win):
        """(mom, buy_share, buy_sol, buyers, trades, rq_growth) over `win` slots.

        Returns None unless the coin was actually observed across most of the
        window (a from-birth price ratio would flatter every newborn coin).
        """
        lo = slot - win
        hist = c.hist
        if not hist or hist[0][0] > lo + win * 0.35:
            return None
        p_then = None
        rq_then = None
        for s, p, rq in reversed(hist):
            if s <= lo:
                p_then, rq_then = p, rq
                break
            p_then, rq_then = p, rq
        if p_then is None or p_then <= 0:
            return None
        p_now = hist[-1][1]
        rq_now = hist[-1][2]
        buy = 0.0
        sell = 0.0
        buyers = set()
        n = 0
        for s, sol, user in reversed(c.flow):
            if s <= lo:
                break
            n += 1
            if sol >= 0:
                buy += sol
                buyers.add(user)
            else:
                sell -= sol
        total = buy + sell
        share = buy / total if total > 0 else 0.0
        rq_growth = rq_now / rq_then if rq_then and rq_then > 0.05 else 1.0
        return (p_now / p_then - 1.0, share, buy, len(buyers), n, rq_growth)

    # ---------- batch handling ----------

    def on_batch(self, state, batch):
        p = self.p
        slot = batch["slot"]
        seq = batch["seq"]
        touched = []

        for e in batch["events"]:
            mint = e["mint"]
            c = self._coin(mint, slot)
            kind = e["event"]
            if kind == "CreateEvent":
                c.created = e["slot"]
                c.creator = e.get("creator")
                c.res = (int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
                         0, int(e["real_token_reserves"]))
            elif kind == "TradeEvent":
                vq = int(e["virtual_quote_reserves"])
                vt = int(e["virtual_token_reserves"])
                rq = int(e["real_quote_reserves"])
                c.res = (vq, vt, rq, int(e["real_token_reserves"]))
                price = vq / vt if vt > 0 else 0.0
                c.hist.append((e["slot"], price, rq / LAM))
                if len(c.hist) > 900:
                    del c.hist[: len(c.hist) - 900]
                sol = int(e["quote_amount"]) / LAM
                c.flow.append((e["slot"], sol if e["is_buy"] else -sol, e.get("user", "")))
                if len(c.flow) > 900:
                    del c.flow[: len(c.flow) - 900]
                if price > c.peak:
                    c.peak = price
                if c.ref_price is None and rq >= LAM:
                    c.ref_price = price
                c.last_trade = e["slot"]
                c.n_trades += 1
                user = e.get("user", "")
                tamt = int(e["token_amount"])
                bal = c.holders.get(user, 0)
                if e["is_buy"]:
                    c.holders[user] = bal + tamt
                    c.holders_total += tamt
                else:
                    if bal > 0 and tamt >= 0.5 * bal and c.holders_total > 0 and bal >= 0.1 * c.holders_total:
                        c.top_sold_slot = e["slot"]
                    c.holders[user] = bal - tamt
                    c.holders_total -= min(tamt, bal) if bal > 0 else 0
                if c.creator is not None and user == c.creator and not e["is_buy"]:
                    c.creator_sold = e["slot"]
                touched.append(mint)

        # fold fills into my mirrors
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            mint = f["mint"]
            off = self.offset.setdefault(mint, [0, 0])
            fee = int(f.get("fee_lamports", "0"))
            quote = int(f["quote_lamports"])
            tokens = int(f["token_amount"])
            if f["side"] == "buy":
                off[0] += quote - fee
                off[1] += tokens
                if quote >= LAM // 100:
                    self.bought_mints.add(mint)
                if mint not in self.pos:
                    c = self.coins.get(mint)
                    price = c.hist[-1][1] if c and c.hist else 0.0
                    target, ignition = self.pending_entry.pop(mint, (0.0, False))
                    self.pos[mint] = Pos(slot, price, False, self.entries.get(mint, 0),
                                         target=target, ignition=ignition)
            else:
                off[0] -= quote + fee
                off[1] -= tokens
                if mint not in state.positions and mint in self.pos:
                    old = self.pos.pop(mint)
                    self.exited_at[mint] = slot
                    c = self.coins.get(mint)
                    if old.peak_ratio >= 1.25 and c is not None and c.hist:
                        self.won[mint] = c.hist[-1][1]

        # positions closed by the harness (complete/flatten) vanish from state;
        # a mint with a buy still in flight is not closed, just unfilled
        pending_buys = {po.order["mint"] for po in state.pending.values()
                        if po.order["side"] == "buy"}
        for mint in list(self.pos):
            if mint not in state.positions and mint not in pending_buys:
                del self.pos[mint]
                self.exited_at[mint] = slot

        orders = []
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        max_orders = state.hello["caps"]["max_orders_per_batch"]
        selling = set()

        pending_sells = {po.order["mint"] for po in state.pending.values()
                         if po.order["side"] == "sell"}

        def add_sell(mint, frac, slip):
            hold = state.positions.get(mint)
            if hold is None or mint in selling or mint in pending_sells or len(orders) >= max_orders:
                return
            amt = hold.token_amount if frac >= 1.0 else int(hold.token_amount * frac)
            if amt <= 0:
                return
            if free < tx:
                return
            orders.append({"side": "sell", "mint": mint, "token_amount": amt,
                           "max_slippage_bps": slip})
            selling.add(mint)

        # ---- exits ----
        for mint in sorted(state.positions):
            hold = state.positions[mint]
            pos = self.pos.get(mint)
            c = self.coins.get(mint)
            if pos is None:
                price = c.hist[-1][1] if c and c.hist else 0.0
                pos = Pos(slot, price, False, self.entries.get(mint, 0))
                self.pos[mint] = pos
            r = self._ratio(state, mint)
            price = c.hist[-1][1] if c and c.hist else 0.0
            if r > pos.peak_ratio:
                pos.peak_ratio = r
            if price > pos.peak_price:
                pos.peak_price = price
            held = slot - pos.entry_slot
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                continue
            if pos.filler:
                if r >= 1.12 or r <= 0.9 or held >= p["filler_hold"]:
                    add_sell(mint, 1.0, p["sell_slip"])
                continue
            # creator dumped this batch / very recently
            if c is not None and slot - c.creator_sold <= 6:
                add_sell(mint, 1.0, p["panic_slip"])
                continue
            # a top holder just dumped most of their bag: front-run the rest
            if c is not None and slot - c.top_sold_slot <= 6:
                add_sell(mint, 1.0, p["panic_slip"])
                continue
            # sell-flow dump
            w = self._window(c, slot, 70) if c else None
            if (w is not None and pos.peak_price > 0 and price <= pos.peak_price * p["dump_drop"]
                    and (1.0 - w[1]) >= p["dump_sell_share"]):
                add_sell(mint, p["dump_frac"], p["panic_slip"])
                if p["dump_frac"] >= 1.0:
                    continue
            if r <= p["hard_stop"]:
                add_sell(mint, 1.0, p["panic_slip"])
                continue
            if p["flow_exit_share"] > 0 and r < 1.12 and c is not None:
                fs = self._flow_share(c, slot, 40)
                if fs is not None and (1.0 - fs) >= p["flow_exit_share"]:
                    add_sell(mint, 1.0, p["sell_slip"])
                    continue
            tf = p["trail_frac_late"] if pos.tp_done >= len(p["tp_steps"]) else p["trail_frac"]
            if pos.peak_ratio >= p["trail_arm"] and r <= pos.peak_ratio * (1.0 - tf):
                add_sell(mint, 1.0, p["sell_slip"])
                continue
            steps = p["tp_steps"]
            if pos.tp_done < len(steps) and r >= steps[pos.tp_done][0]:
                add_sell(mint, steps[pos.tp_done][1], p["sell_slip"])
                pos.tp_done += 1
                continue
            if held >= p["qk_slots"] and pos.peak_ratio < p["qk_peak"] and r < p["qk_ratio"]:
                add_sell(mint, 1.0, p["sell_slip"])
                continue
            if held >= p["qk2_slots"] and r < p["qk2_ratio"] and pos.peak_ratio < 1.12:
                add_sell(mint, 1.0, p["sell_slip"])
                continue
            if held >= p["time_stop"] and r < 1.25:
                add_sell(mint, 1.0, p["sell_slip"])
                continue
            if c is not None and slot - c.last_trade >= p["inactive_slots"] and r < 1.05:
                add_sell(mint, 1.0, p["sell_slip"])
                continue

        # ---- adds (pyramid into strength) ----
        slots_free = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        for mint in sorted(state.positions):
            if len(orders) >= max_orders:
                break
            if mint in selling:
                continue
            pos = self.pos.get(mint)
            c = self.coins.get(mint)
            if pos is None or c is None or pos.filler:
                continue
            hold = state.positions[mint]
            if hold.cost_lamports >= p["max_pos_cost"] * LAM:
                continue
            r = self._ratio(state, mint)
            # pullback add: buy the retrace inside an intact uptrend
            if (not pos.pb_done and pos.peak_ratio >= 1.2 and r >= 1.02
                    and slot - pos.last_add >= p["add_gap"]):
                price = c.hist[-1][1] if c.hist else 0.0
                if pos.peak_price > 0 and price <= p["pb_add_drop"] * pos.peak_price:
                    w = self._window(c, slot, 60)
                    if w is None or w[1] >= 0.45:
                        cap = state.max_buy_lamports(mint)
                        amt = min(cap, int(p["pb_add_size"] * LAM))
                        if amt >= int(p["min_cap"] * LAM) and free >= amt + tx + int(p["cash_reserve"] * LAM):
                            orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                                           "max_slippage_bps": p["buy_slip"]})
                            free -= amt + tx
                            pos.pb_done = True
                            pos.last_add = slot
                            continue
            steps = p["add_steps"]
            if pos.adds >= len(steps) or slot - pos.last_add < p["add_gap"]:
                continue
            need, size = steps[pos.adds]
            if r < need:
                continue
            # only add while the coin still holds near its peak and flow is not
            # collapsing: capital concentrates in proven, intact runners
            price = c.hist[-1][1] if c.hist else 0.0
            if pos.peak_price > 0 and price < 0.85 * pos.peak_price:
                continue
            w = self._window(c, slot, 60)
            if w is not None and w[0] < -0.04:
                continue
            cap = state.max_buy_lamports(mint)
            amt = min(cap, int(size * LAM))
            if amt < int(p["min_cap"] * LAM) or free < amt + tx + int(p["cash_reserve"] * LAM):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                           "max_slippage_bps": p["buy_slip"]})
            free -= amt + tx
            pos.adds += 1
            pos.last_add = slot

        # ---- entries ----
        cands = []
        seen_touched = set()
        for mint in touched:
            if mint in seen_touched:
                continue
            seen_touched.add(mint)
            if mint in state.positions or mint in selling:
                continue
            if self.entries.get(mint, 0) >= p["max_entries_mint"]:
                continue
            if slot - self.exited_at.get(mint, -10**9) < p["cooldown"]:
                continue
            c = self.coins[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete or not c.hist:
                continue
            age = slot - (c.created if c.created is not None else c.first_seen)
            if slot - c.creator_sold < p["creator_sell_block"]:
                continue
            _s, price, rq = c.hist[-1]
            if price <= 0:
                continue
            score = None
            strong = False
            ignition = False
            target = 0.0
            if c.ref_price and price >= p["ext_max"] * c.ref_price:
                continue  # already extended: chasing here buys the top
            if price < p["near_peak"] * c.peak:
                continue
            if self._top_holder_share(c) >= p["top_holder_max"]:
                continue  # one wallet can dump this curve at will
            if slot - c.top_sold_slot < 300:
                continue
            if p["flow_share_min"] > 0:
                wf = self._window(c, slot, 100)
                if wf is None or wf[1] < p["flow_share_min"]:
                    continue
            # lane A: velocity — deep reserves reached fast after create; later
            # milestones re-arm the lane so second legs can be re-entered
            thresholds = (p["vel_rq"],) + tuple(p["vel_steps"])
            if c.vel_step < len(thresholds) and rq >= thresholds[c.vel_step]:
                first = c.vel_step == 0
                c.vel_step += 1
                if not first or age <= p["vel_slots"]:
                    if p["vel_accel_min"] > 0:
                        lo = slot - 60
                        rq_then = None
                        for s, _p, rqv in reversed(c.hist):
                            if s <= lo:
                                rq_then = rqv
                                break
                            rq_then = rqv
                        if rq_then is None or rq - rq_then < p["vel_accel_min"]:
                            continue
                    if p["tape_min"] > 0:
                        n_tape = 0
                        for s, _sol, _u in reversed(c.flow):
                            if s <= slot - 100:
                                break
                            n_tape += 1
                        if n_tape < p["tape_min"]:
                            continue
                    if p["flow300_min"] > 0:
                        fs = self._flow_share(c, slot, 300)
                        if fs is None or fs < p["flow300_min"]:
                            continue
                    if p["arm_slots"] > 0 or p["survive_slots"] > 0:
                        c.arm_slot = slot
                        c.arm_price = price
                    else:
                        score = 1.0 + min(rq, 40.0) * 0.01
                        target = p["vel_probe"]
            # two-stage: armed at the cross, enter on a new high shortly after
            if (score is None and p["arm_slots"] > 0 and slot - c.arm_slot <= p["arm_slots"]
                    and price > c.arm_price):
                score = 1.0 + min(rq, 40.0) * 0.01
                target = p["vel_probe"]
                c.arm_slot = -10**9
            # survivor entry: the coin held its reserves and price after the cross
            if (score is None and p["survive_slots"] > 0
                    and slot - c.arm_slot >= p["survive_slots"]
                    and rq >= p["survive_rq"] and price >= 0.9 * c.peak):
                score = 1.0 + min(rq, 40.0) * 0.01
                target = p["vel_probe"]
                c.arm_slot = -10**9
            # re-entry lane: a proven winner making a new high above our exit
            if (score is None and p["reentry"] and mint in self.won
                    and slot - self.exited_at.get(mint, -10**9) >= 150
                    and rq >= 18.0 and price >= 1.04 * self.won[mint]):
                score = 1.05 + min(rq, 40.0) * 0.008
                target = p["vel_probe"]
            # lane B: mature sustained — deep, active, holding near its peak
            if score is None and not c.mat_done and rq >= p["mat_rq"] and age >= p["mat_age_min"]:
                w = self._window(c, slot, p["mat_trades_win"])
                if w is not None and w[4] >= p["mat_trades_min"]:
                    c.mat_done = True
                    score = 0.9 + min(rq, 40.0) * 0.008
                    target = p["mat_probe"]
            # lane C: graduation run — very deep curve still near its peak
            if score is None and not c.ig_done and rq >= p["grad_rq"]:
                c.ig_done = True
                score = 1.1 + min(rq, 80.0) * 0.005
                target = p["grad_probe"]
            if score is not None:
                cands.append((-score, mint, strong, ignition, target))
        cands.sort()
        for _neg, mint, strong, ignition, target in cands:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            if slot - self.last_entry_slot < p["entry_gap"] and not strong:
                continue
            cap = state.max_buy_lamports(mint)
            stake = int(target * LAM)
            amt = min(cap, stake)
            if amt < int(p["min_cap"] * LAM):
                continue
            if free < amt + tx + int(p["cash_reserve"] * LAM):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                           "max_slippage_bps": p["buy_slip"]})
            free -= amt + tx
            slots_free -= 1
            self.entries[mint] = self.entries.get(mint, 0) + 1
            self.last_entry_slot = slot
            self.pending_entry[mint] = (target, ignition)

        # ---- guardrail filler ----
        if (seq >= p["filler_seq"] and len(self.bought_mints) < p["filler_target"]
                and slots_free > 0 and len(orders) < max_orders):
            best = None
            for mint in seen_touched:
                if mint in state.positions or mint in self.bought_mints:
                    continue
                c = self.coins[mint]
                curve = state.curves.get(mint)
                if curve is None or curve.complete or not c.hist:
                    continue
                _s, price, rq = c.hist[-1]
                if rq < 6.0 or price <= 0:
                    continue
                age = slot - (c.created if c.created is not None else c.first_seen)
                if age > 9000:
                    continue
                w = self._window(c, slot, 200)
                if w is None or w[1] < 0.5 or not (-0.15 <= w[0] <= 0.5):
                    continue
                key = (-rq, mint)
                if best is None or key < best[0]:
                    best = (key, mint)
            if best is not None:
                mint = best[1]
                cap = state.max_buy_lamports(mint)
                amt = min(cap, int(p["filler_size"] * LAM))
                if amt >= LAM // 100 and free >= amt + tx:
                    orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                                   "max_slippage_bps": p["buy_slip"]})
                    free -= amt + tx
                    slots_free -= 1
                    c = self.coins[mint]
                    price = c.hist[-1][1] if c.hist else 0.0
                    self.pos[mint] = Pos(slot, price, True, self.entries.get(mint, 0))

        return orders


if __name__ == "__main__":
    makefun_bot.run(Strategy().on_batch)
