"""Local replay simulator mirroring sim/engine.ts semantics for fast iteration.

Loads the kit dev dataset once, then runs a Strategy (from main.py) through
batches built exactly like the harness: one batch per slot with events,
orders resolve at slot+2 against offset-shifted reserves, curve fees from
the landing trade (95/30 fallback), tx fee 105000 lamports, seeded 2%
failed-tx draw (SplitMix64 keyed like sim/rng.ts, public fail key of the
dev seed when known), rejections free, completes and end-of-data flatten
positions. The bot sees state through the real SDK BotState.

Usage:
  python3 tools/sim.py                  # run PARAMS from main.py
  python3 tools/sim.py --sweep file.json
  python3 tools/sim.py --params '{"mom_min":0.5}'
"""

import argparse
import gzip
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))

import makefun_bot  # noqa: E402
import main as bot_main  # noqa: E402

KIT = os.environ.get(
    "PUMPFUN_KIT",
    "/home/hatch/workspace/makefun/pumpfun-kit/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8-kit",
)
LAM = 1_000_000_000
BPS = 10_000
TX_FEE = 105_000
CAPITAL = 10 * LAM
SEED = "1793588980"  # placeholder; only keys the failed-tx draw in sim

HELLO = {
    "type": "hello",
    "protocol": "agent-fun/replay/v2",
    "seed": SEED,
    "universe": {"program": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P", "quote": "SOL",
                 "mayhem": "excluded", "exclude_cashback": True,
                 "sample": {"hash": "sha256", "modulus": 1, "residue": 0}},
    "capital": {"lamports": str(CAPITAL)},
    "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
             "max_orders_per_batch": 16, "shorts": False, "leverage": False},
    "latency_slots": 2,
    "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
             "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
             "failed_tx_bps": 200},
}

MASK = (1 << 64) - 1
GAMMA = 0x9E3779B97F4A7C15


def mix64(z):
    z &= MASK
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & MASK
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & MASK
    return z ^ (z >> 31)


def keyed(seed, *parts):
    h = mix64((seed + GAMMA) & MASK)
    for p in parts:
        h = mix64((h ^ (p & MASK)) + GAMMA)
    return h


FAIL_KEY = keyed(int(SEED), 0x6661696C2D6B6579)


def tx_fails(seq, index):
    return keyed(FAIL_KEY, 0x6661696C65642D74, seq, index) % 10000 < 200


def fee_of(amount, bps):
    return -(-amount * bps // BPS)


def quote_buy(spend, s, pb, cb):
    vq, vt, rq, rt = s
    net0 = spend * BPS // (BPS + pb + cb)
    fee = fee_of(net0, pb)
    cfee = fee_of(net0, cb)
    over = net0 + fee + cfee - spend if net0 + fee + cfee > spend else 0
    q = net0 - over
    t = 0 if q <= 1 else ((q - 1) * vt) // (vq + q - 1)
    if t > rt:
        if rt == 0:
            return 0, 0, 0, 0, 0
        q = (rt * vq) // (vt - rt) + 1
        fee = fee_of(q, pb)
        cfee = fee_of(q, cb)
        return q, rt, fee, cfee, q + fee + cfee
    return q, t, fee, cfee, q + fee + cfee


def quote_sell(t, s, pb, cb):
    vq, vt, rq, rt = s
    q = (t * vq) // (vt + t)
    fee = fee_of(q, pb)
    cfee = fee_of(q, cb)
    return q, fee, cfee, q - fee - cfee


def offset_reserves(rec, off):
    vq, vt, rq, rt = rec
    oq, ot = off
    num, den = 1, 1
    if ot > rt:
        num, den = rt, ot
    if oq < 0 and rq * den < num * -oq:
        num, den = rq, -oq
    def scale(x):
        if num == den:
            return x
        return (x * num) // den if x >= 0 else -((-x * num) // den)
    q = scale(oq)
    t = scale(ot)
    return vq + q, vt - t, rq + q, rt - t


def load_batches(slot_lo=None, slot_hi=None, drop_mints=frozenset()):
    by_slot = {}
    for f in sorted(glob.glob(os.path.join(KIT, "dataset/events/*.gz"))):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                e = json.loads(line)
                if e["mint"] in drop_mints:
                    continue
                if slot_lo is not None and e["slot"] < slot_lo:
                    continue
                if slot_hi is not None and e["slot"] > slot_hi:
                    continue
                by_slot.setdefault(e["slot"], []).append(e)
    slots = sorted(by_slot)
    for s in slots:
        by_slot[s].sort(key=lambda e: (e["mint"], e["chain_seq"]))
    return slots, by_slot


class MintRt:
    __slots__ = ("state", "state_slot", "last_trade_slot", "last_pb", "last_cb", "complete", "off")

    def __init__(self, state, slot):
        self.state = state
        self.state_slot = slot
        self.last_trade_slot = -1
        self.last_pb = 95
        self.last_cb = 30
        self.complete = False
        self.off = [0, 0]


def run_sim(strategy, slots, by_slot, end_slot=None):
    if end_slot is None:
        end_slot = slots[-1]
    state = makefun_bot.BotState(HELLO)
    mints = {}
    positions = {}  # mint -> [tokens, cost]
    cash = CAPITAL
    pending = []    # dicts with fill_slot
    undelivered = []
    used_ids = set()
    spent = {"seq": -1, "by": {}}
    seq = 0
    equity = [CAPITAL]
    coin_pnl = {}
    coin_fills = {}
    open_trip = {}  # mint -> bought lamports
    trips = []      # (mint, bought, pnl)
    trip_pnl = {}
    rejects = {}
    n_failed = 0
    n_filled = 0
    close_n = 0

    def flow(mint, delta, filled):
        nonlocal n_filled
        coin_pnl[mint] = coin_pnl.get(mint, 0) + delta
        if filled:
            coin_fills[mint] = coin_fills.get(mint, 0) + 1
            n_filled += 1
        if mint in trip_pnl:
            trip_pnl[mint] += delta

    def record(fill):
        undelivered.append(fill)

    def reject(p, reason):
        rejects[reason] = rejects.get(reason, 0) + 1
        record({"client_id": p["order"]["client_id"], "mint": p["order"]["mint"],
                "side": p["order"]["side"], "status": "rejected", "reason": reason,
                "seq": p["seq"], "slot": p["fill_slot"]})

    def close_trip(mint):
        if mint in open_trip:
            trips.append((mint, open_trip.pop(mint), trip_pnl.pop(mint, 0)))

    def force_close(mint, slot):
        nonlocal cash, close_n
        pos = positions.get(mint)
        if not pos:
            return
        m = mints[mint]
        t = pos[0]
        s = offset_reserves(m.state, m.off)
        q, fee, cfee, proceeds = quote_sell(t, s, m.last_pb, m.last_cb)
        if q > s[2]:
            q = s[2]
            fee = fee_of(q, m.last_pb)
            cfee = fee_of(q, m.last_cb)
            proceeds = q - fee - cfee
        close_n += 1
        if proceeds - TX_FEE <= 0:
            del positions[mint]
            close_trip(mint)
            record({"client_id": f"_writeoff_{close_n}", "mint": mint, "side": "sell",
                    "status": "filled", "quote_lamports": "0", "token_amount": str(t),
                    "fee_lamports": "0", "seq": seq, "slot": slot})
            flow(mint, 0, True)
            return
        cash += proceeds - TX_FEE
        m.off[0] -= q
        m.off[1] -= t
        del positions[mint]
        flow(mint, proceeds - TX_FEE, True)
        close_trip(mint)
        record({"client_id": f"_flatten_{close_n}", "mint": mint, "side": "sell",
                "status": "filled", "quote_lamports": str(proceeds), "token_amount": str(t),
                "fee_lamports": str(fee + cfee), "seq": seq, "slot": slot})

    def failed(p):
        nonlocal cash, n_failed
        if not tx_fails(p["seq"], p["index"]):
            return False
        cash -= TX_FEE
        n_failed += 1
        flow(p["order"]["mint"], -TX_FEE, False)
        record({"client_id": p["order"]["client_id"], "mint": p["order"]["mint"],
                "side": p["order"]["side"], "status": "failed",
                "tx_fee_lamports": str(TX_FEE), "seq": p["seq"], "slot": p["fill_slot"]})
        return True

    def resolve(p):
        nonlocal cash
        if p["reject"]:
            return reject(p, p["reject"])
        mint = p["order"]["mint"]
        m = mints[mint]
        if m.complete:
            return reject(p, "token_complete")
        pb, cb = (m.last_pb, m.last_cb) if m.last_trade_slot == p["fill_slot"] else (95, 30)
        slip = p["order"]["max_slippage_bps"]
        s = offset_reserves(m.state, m.off)
        dec = p["decision"]
        if p["order"]["side"] == "sell":
            t = int(p["order"]["token_amount"])
            pos = positions.get(mint)
            if pos is None or pos[0] < t:
                return reject(p, "insufficient_tokens")
            q, fee, cfee, proceeds = quote_sell(t, s, pb, cb)
            if q > s[2]:
                return reject(p, "max_order_size")
            if proceeds <= 0:
                return reject(p, "zero_amount")
            expected = quote_sell(t, dec, pb, cb)[3]
            if proceeds * BPS < expected * (BPS - slip):
                return reject(p, "max_slippage")
            if cash < TX_FEE:
                return reject(p, "insufficient_cash")
            if failed(p):
                return
            cash += proceeds - TX_FEE
            removed = pos[1] if pos[0] == t else pos[1] * t // pos[0]
            pos[0] -= t
            pos[1] -= removed
            m.off[0] -= q
            m.off[1] -= t
            flow(mint, proceeds - TX_FEE, True)
            if pos[0] == 0:
                del positions[mint]
                close_trip(mint)
            record({"client_id": p["order"]["client_id"], "mint": mint, "side": "sell",
                    "status": "filled", "quote_lamports": str(proceeds), "token_amount": str(t),
                    "fee_lamports": str(fee + cfee), "seq": p["seq"], "slot": p["fill_slot"]})
            return
        spend = int(p["order"]["quote_lamports"])
        held = positions.get(mint)
        if (held is None or held[0] == 0) and len(positions) >= 5:
            return reject(p, "max_open_positions")
        if spent["seq"] != p["seq"]:
            spent["seq"] = p["seq"]
            spent["by"] = {}
        total = spent["by"].get(mint, 0) + spend
        if total * BPS > dec[2] * 100:
            return reject(p, "max_order_size")
        spent["by"][mint] = total
        q, t, fee, cfee, paid = quote_buy(spend, s, pb, cb)
        if t == 0:
            return reject(p, "zero_amount")
        expected = quote_buy(spend, dec, pb, cb)[1]
        if t * BPS < expected * (BPS - slip):
            return reject(p, "max_slippage")
        if cash < spend + TX_FEE:
            return reject(p, "insufficient_cash")
        if failed(p):
            return
        cash -= paid + TX_FEE
        opening = held is None or held[0] == 0
        if held is None:
            held = [0, 0]
            positions[mint] = held
        held[0] += t
        held[1] += paid
        m.off[0] += q
        m.off[1] += t
        if opening:
            open_trip[mint] = 0
            trip_pnl[mint] = 0
        open_trip[mint] += paid
        flow(mint, -(paid + TX_FEE), True)
        record({"client_id": p["order"]["client_id"], "mint": mint, "side": "buy",
                "status": "filled", "quote_lamports": str(paid), "token_amount": str(t),
                "fee_lamports": str(fee + cfee), "seq": p["seq"], "slot": p["fill_slot"]})

    def equity_now():
        total = cash
        for mint, pos in positions.items():
            m = mints[mint]
            s = offset_reserves(m.state, m.off)
            q, fee, cfee, proceeds = quote_sell(pos[0], s, m.last_pb, m.last_cb)
            if q > s[2]:
                q = s[2]
                fee = fee_of(q, m.last_pb)
                cfee = fee_of(q, m.last_cb)
                proceeds = q - fee - cfee
            net = proceeds - TX_FEE
            total += net if net > 0 else 0
        return total

    for slot in slots:
        while pending and pending[0]["fill_slot"] < slot:
            resolve(pending.pop(0))
        completed = []
        for e in by_slot[slot]:
            mint = e["mint"]
            if e["event"] == "CreateEvent":
                st = (int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
                      0, int(e["real_token_reserves"]))
                mints[mint] = MintRt(st, slot)
            elif e["event"] == "TradeEvent":
                m = mints.get(mint)
                if m is None:
                    continue
                m.state = (int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
                           int(e["real_quote_reserves"]), int(e["real_token_reserves"]))
                m.state_slot = slot
                m.last_trade_slot = slot
                pb = int(e["fee_basis_points"])
                if pb > 0:
                    m.last_pb = pb
                    m.last_cb = int(e["creator_fee_basis_points"])
            elif e["event"] == "CompleteEvent":
                m = mints.get(mint)
                if m is not None:
                    m.complete = True
                    completed.append(mint)
        for mint in completed:
            if mint in positions:
                force_close(mint, slot)
        while pending and pending[0]["fill_slot"] == slot:
            resolve(pending.pop(0))
        want = set(positions)
        for p in pending:
            if p["order"]["mint"] in mints:
                want.add(p["order"]["mint"])
        marks = []
        for mint in sorted(want):
            m = mints[mint]
            s = offset_reserves(m.state, m.off)
            marks.append({"mint": mint, "slot": m.state_slot,
                          "virtual_token_reserves": str(s[1]), "virtual_quote_reserves": str(s[0]),
                          "real_token_reserves": str(s[3]), "real_quote_reserves": str(s[2])})
        batch = {"type": "batch", "seq": seq, "slot": slot, "events": by_slot[slot],
                 "marks": marks, "fills": undelivered,
                 "account": {"cash_lamports": str(cash),
                             "positions": [{"mint": mi, "token_amount": str(positions[mi][0]),
                                            "cost_lamports": str(positions[mi][1])}
                                           for mi in sorted(positions)]}}
        undelivered = []
        equity.append(equity_now())
        state.apply_batch(batch)
        orders = state.to_orders(strategy.on_batch(state, batch))
        state.record_orders(orders)
        for i, o in enumerate(orders):
            rej = None
            amount = o["quote_lamports"] if o["side"] == "buy" else o["token_amount"]
            if i >= 16:
                rej = "max_orders_per_batch"
            elif o["client_id"] in used_ids:
                rej = "duplicate_client_id"
            elif amount == "0":
                rej = "zero_amount"
            elif o["mint"] not in mints:
                rej = "not_in_universe"
            used_ids.add(o["client_id"])
            m = mints.get(o["mint"])
            pending.append({"order": o, "seq": seq, "index": i, "fill_slot": slot + 2,
                            "reject": rej,
                            "decision": offset_reserves(m.state, m.off) if m else None})
        seq += 1

    while pending:
        p = pending.pop(0)
        if p["fill_slot"] > end_slot:
            reject(p, "after_end")
        else:
            resolve(p)
    for mint in sorted(list(positions)):
        force_close(mint, end_slot)
    equity.append(cash)

    peak = 0
    max_dd = 0.0
    for e in equity:
        peak = max(peak, e)
        if peak > 0:
            max_dd = max(max_dd, (peak - e) / peak)
    counted = [t for t in trips if t[1] >= LAM // 100]
    counted_mints = len({t[0] for t in counted})
    gains = sorted((v for v in coin_pnl.values() if v > 0), reverse=True)
    top3 = sum(gains[:3])
    total_gain = sum(gains)
    pnl = cash - CAPITAL
    return {
        "pnl_sol": pnl / LAM,
        "fills": n_filled,
        "failed": n_failed,
        "rejects": rejects,
        "distinct_mints": len([m for m, n in coin_fills.items() if n > 0]),
        "trips": len(trips),
        "counted_mints": counted_mints,
        "max_dd": max_dd,
        "top3_share": (top3 / total_gain) if total_gain > 0 else 0.0,
        "pnl_without_top3": (pnl - top3) / LAM,
        "win_trips": sum(1 for t in trips if t[2] > 0),
        "coin_pnl": {k: v / LAM for k, v in sorted(coin_pnl.items(), key=lambda kv: -kv[1])},
        "trips_detail": [(m, b / LAM, p / LAM) for m, b, p in trips],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--params", default=None)
    ap.add_argument("--sweep", default=None)
    ap.add_argument("--drop-top3", action="store_true")
    ap.add_argument("--halves", action="store_true")
    args = ap.parse_args()

    slots, by_slot = load_batches()
    print(f"batches={len(slots)} slots {slots[0]}..{slots[-1]}")

    def show(tag, r):
        print(f"{tag}: pnl={r['pnl_sol']:+.3f} SOL fills={r['fills']} failed={r['failed']} "
              f"mints={r['distinct_mints']} counted_mints={r['counted_mints']} trips={r['trips']} "
              f"wins={r['win_trips']} maxDD={r['max_dd']:.1%} top3share={r['top3_share']:.0%} "
              f"pnl_wo_top3={r['pnl_without_top3']:+.3f} rejects={r['rejects']}")

    if args.sweep:
        grid = json.load(open(args.sweep))
        for name, over in grid.items():
            r = run_sim(bot_main.Strategy(over), slots, by_slot)
            show(name, r)
        return

    over = json.loads(args.params) if args.params else None
    r = run_sim(bot_main.Strategy(over), slots, by_slot)
    show("dev", r)
    print("top coins:", list(r["coin_pnl"].items())[:6])
    print("worst coins:", list(r["coin_pnl"].items())[-6:])
    if args.halves:
        mid = slots[len(slots) // 2]
        s1 = [s for s in slots if s <= mid]
        s2 = [s for s in slots if s > mid]
        show("half1", run_sim(bot_main.Strategy(over), s1, by_slot, end_slot=mid))
        show("half2", run_sim(bot_main.Strategy(over), s2, by_slot))
    if args.drop_top3:
        top3 = {m for m, _ in list(r["coin_pnl"].items())[:3]}
        slots2, by2 = load_batches(drop_mints=top3)
        show("drop_top3_coins", run_sim(bot_main.Strategy(over), slots2, by2))


if __name__ == "__main__":
    main()
