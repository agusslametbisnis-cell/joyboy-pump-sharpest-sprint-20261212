"""Sharpest Sprint: a selective early-momentum paper trader for pump.fun curves.

Protocol: agent-fun/replay/v2 (newline JSON on stdin/stdout via vendor/makefun_bot.py).
Capital 10 SOL paper, at most 5 open positions, each buy capped by the harness at
1% of the curve's real SOL reserve, ~1.25% curve fees per side plus a fixed tx fee.

Idea in one paragraph: most fresh pump.fun coins die within minutes, and every
round trip pays roughly 3% in fees, so the bot only buys a launch after other
wallets have already proven demand (several distinct non-creator buyers, buy
volume dominating sell volume, positive recent net flow, creator not selling,
real reserve big enough that the 1% cap allows a meaningful order), sizes up
only for the strongest tape, adds once to a winner that keeps climbing, and
exits on a layered rule set (partial take-profit, trailing stop, hard
stop-loss, creator-sell, flow reversal, staleness, max hold). A pacing rule
relaxes the entry bar only as far as needed to clear the guardrail of a
>=0.01 SOL round trip on at least 20 coins inside the 6-hour window, so
selectivity is spent where it pays and never hoarded past the minimum bar.

Deterministic: no clock, no randomness, no I/O beyond the protocol. All
decisions are a pure function of the batches received.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# ---- window / guardrail pacing -------------------------------------------------
WINDOW_SLOTS = 54_000          # ~6 hours at ~0.4 s/slot
GUARDRAIL_COINS = 20           # round trips of >= 0.01 SOL required
PACE_TARGET = 24               # aim above the bar so rejects/deaths still clear it
STOP_BUY_FRACTION = 0.93       # no fresh entries in the last stretch
FORCE_EXIT_FRACTION = 0.985    # flatten ourselves before the harness does

# ---- entry ---------------------------------------------------------------------
MIN_BUY = 12_000_000           # 0.012 SOL: above the 0.01 guardrail with buffer
BASE_STAKE = 12_000_000        # 0.012 SOL: minimum viable, fees dominate bigger bets
STRONG_STAKE = 20_000_000      # 0.02 SOL for the strongest tape
MAX_COIN_SPEND = 35_000_000   # hard per-coin ceiling including the add
MIN_REAL = 1_200_000_000       # real reserve >= 1.2 SOL so the 1% cap >= MIN_BUY
MAX_REAL = 45_000_000_000      # beyond this the easy multiple is gone
MIN_AGE = 2                    # slots after create before a first buy
MAX_AGE = 160                  # ~64 s: still early, tape already readable
FLOW_WINDOW = 15               # slots of recent net flow
# (distinct buyers, buy/sell volume ratio, recent net flow lamports, max run-up x)
TIER_STRICT = (8, 4.0, 600_000_000, 1.8)
TIER_STANDARD = (6, 3.0, 400_000_000, 2.0)
TIER_RELAXED = (4, 2.0, 200_000_000, 2.4)
BUY_SLIPPAGE_BPS = 1_500

# ---- exit ----------------------------------------------------------------------
TP1_BPS = 1_000                # +10% net of estimated sell fees: bank most
TP1_PART_BPS = 8_000
TP_FULL_BPS = 9_000            # +90%: take it all, curves rarely round-trip back
SL_BPS = 500                   # -5% hard stop: fresh curves gap, cut fast
TRAIL_ARM_BPS = 800            # trailing stop arms at +8%
TRAIL_BPS = 600                # exit 6% under the best estimated value
MAX_HOLD = 200                 # ~80 s for a position that is not working
MAX_HOLD_WINNER = 1_800        # a trending winner may run
STALE_SLOTS = 60               # no trade for ~24 s while held: leave
SELL_SLIPPAGE_BPS = 10_000     # exits must fill; price is whatever the curve says


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0", "dev_buy", "dev_sold",
        "buyers", "buy_vol", "sell_vol", "trades", "last_trade_slot",
        "flow", "big_sell_bps", "entered", "entry_slot", "entry_price",
        "peak_value_ratio", "tp1_done", "adds", "spent", "exit_sent",
        "last_buy_slot",
    )

    def __init__(self, mint, slot, creator, vq0, vt0):
        self.mint = mint
        self.create_slot = slot
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0
        self.dev_sold = False
        self.buyers = set()
        self.buy_vol = 0
        self.sell_vol = 0
        self.trades = 0
        self.last_trade_slot = slot
        self.flow = []            # (slot, signed lamports)
        self.big_sell_bps = 0
        self.entered = False
        self.entry_slot = None
        self.entry_price = 0.0
        self.peak_value_ratio = 1.0
        self.tp1_done = False
        self.adds = 0
        self.spent = 0
        self.exit_sent = False
        self.last_buy_slot = -10**9


class Bot:
    def __init__(self):
        self.coins = {}           # mint -> Coin, insertion ordered
        self.start_slot = None
        self.round_trips = set()  # mints with a filled >=0.01 buy and a sell sent/filled
        self.bought_filled = {}   # mint -> filled buy lamports (from fills)
        self.sold_filled = set()

    # -- tape tracking -----------------------------------------------------------
    def observe(self, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        for f in batch.get("fills", []):
            mint = f.get("mint")
            if not mint:
                continue
            # Fill shapes vary; read defensively and only for guardrail counting.
            side = f.get("side")
            status = f.get("status", "filled")
            if status != "filled":
                continue
            if side == "buy":
                amt = 0
                for k in ("quote_lamports", "sol_amount", "quote_amount", "amount"):
                    if f.get(k) is not None:
                        try:
                            amt = int(f[k])
                        except (TypeError, ValueError):
                            amt = 0
                        break
                self.bought_filled[mint] = self.bought_filled.get(mint, 0) + amt
            elif side == "sell":
                self.sold_filled.add(mint)
        for mint in self.sold_filled:
            if self.bought_filled.get(mint, 0) >= 10_000_000:
                self.round_trips.add(mint)

        for e in batch["events"]:
            kind = e.get("event")
            mint = e.get("mint")
            if not mint:
                continue
            if kind == "CreateEvent":
                if mint not in self.coins:
                    self.coins[mint] = Coin(
                        mint, e.get("slot", slot), e.get("creator") or e.get("user"),
                        int(e.get("virtual_quote_reserves") or 0),
                        int(e.get("virtual_token_reserves") or 0),
                    )
            elif kind == "TradeEvent":
                c = self.coins.get(mint)
                if c is None:
                    # First seen mid-life (created before the window): age unknown,
                    # treat create as now so the age gate keeps us out of stale coins
                    # unless the tape from here is exceptional.
                    c = Coin(mint, e.get("slot", slot), e.get("creator"),
                             int(e.get("virtual_quote_reserves") or 0),
                             int(e.get("virtual_token_reserves") or 0))
                    self.coins[mint] = c
                sol = int(e.get("quote_amount") or e.get("sol_amount") or 0)
                user = e.get("user")
                c.trades += 1
                c.last_trade_slot = e.get("slot", slot)
                if e.get("is_buy"):
                    c.buy_vol += sol
                    c.flow.append((c.last_trade_slot, sol))
                    if user and user == c.creator:
                        c.dev_buy += sol
                    elif user:
                        c.buyers.add(user)
                else:
                    c.sell_vol += sol
                    c.flow.append((c.last_trade_slot, -sol))
                    if user and user == c.creator:
                        c.dev_sold = True
                    real = int(e.get("real_quote_reserves") or 0)
                    if real > 0:
                        c.big_sell_bps = max(c.big_sell_bps, sol * 10_000 // (real + sol))
                # keep the flow window bounded
                cutoff = slot - FLOW_WINDOW - 5
                while c.flow and c.flow[0][0] < cutoff:
                    c.flow.pop(0)

    # -- helpers -------------------------------------------------------------------
    def recent_flow(self, c, slot):
        return sum(v for s, v in c.flow if s >= slot - FLOW_WINDOW)

    def est_value_ratio(self, state, mint, holding):
        """Estimated net sell proceeds / cost, using current curve reserves."""
        curve = state.curves.get(mint)
        if curve is None or holding.cost_lamports <= 0:
            return None
        vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
        if vq <= 0 or vt <= 0:
            return None
        gross = vq * holding.token_amount // (vt + holding.token_amount)
        net = gross * 9_875 // 10_000 - state.tx_fee_lamports()
        return net / holding.cost_lamports

    def pace_deficit(self, state, slot):
        """How far behind the guardrail pace we are (0 = on/ahead of pace)."""
        if self.start_slot is None:
            return 0
        elapsed = max(0, slot - self.start_slot)
        expected = PACE_TARGET * elapsed / WINDOW_SLOTS
        have = len(self.round_trips) + state.committed_position_count()
        return expected - have

    def entry_score(self, state, c, slot, deficit):
        """Return (score, stake) if the coin qualifies now, else None.

        Thresholds form three tiers: strict while ahead of pace, standard when
        roughly on pace, relaxed only when the guardrail itself is at risk.
        """
        curve = state.curves.get(c.mint)
        if curve is None or curve.complete or c.entered or c.dev_sold:
            return None
        age = slot - c.create_slot
        if age < MIN_AGE or age > MAX_AGE:
            return None
        real = curve.real_quote_reserves
        if real < MIN_REAL or real > MAX_REAL:
            return None
        cap = state.max_buy_lamports(c.mint)
        if cap < MIN_BUY:
            return None
        if c.vq0 <= 0 or c.vt0 <= 0 or curve.virtual_token_reserves <= 0:
            return None
        runup = (curve.virtual_quote_reserves / curve.virtual_token_reserves) / (c.vq0 / c.vt0)
        flow = self.recent_flow(c, slot)
        buyers = len(c.buyers)
        ratio = c.buy_vol / max(1, c.sell_vol)

        elapsed = 0.0
        if self.start_slot is not None:
            elapsed = max(0, slot - self.start_slot) / WINDOW_SLOTS
        have = len(self.round_trips) + state.committed_position_count()
        if elapsed > 0.75 and have < GUARDRAIL_COINS:
            # Guardrail at risk late: take any tape that is not an obvious rug.
            need_buyers, need_ratio, need_flow, max_runup = (2, 1.2, 50_000_000, 3.0)
        elif elapsed > 0.55 and have < GUARDRAIL_COINS:
            need_buyers, need_ratio, need_flow, max_runup = TIER_RELAXED
        elif deficit <= -2:      # ahead of pace: be picky
            need_buyers, need_ratio, need_flow, max_runup = TIER_STRICT
        elif deficit <= 2:     # on pace: standard bar
            need_buyers, need_ratio, need_flow, max_runup = TIER_STANDARD
        else:                  # behind: guardrail first, still no obvious rugs
            need_buyers, need_ratio, need_flow, max_runup = TIER_RELAXED

        if buyers < need_buyers or ratio < need_ratio or flow < need_flow:
            return None
        if runup < 1.03 or runup > max_runup:
            return None
        if c.big_sell_bps > 1_800:            # someone already dumped >18% of reserve
            return None
        if c.dev_buy > real * 0.45:           # creator holds too much of the float
            return None
        if c.trades < 6:
            return None

        score = (
            min(buyers, 20) * 1.0
            + min(ratio, 8.0) * 2.0
            + min(flow / SOL, 3.0) * 3.0
            + min(real / SOL, 20.0) * 0.25
            - max(0.0, runup - 1.6) * 4.0
        )
        stake = STRONG_STAKE if score >= 30 else BASE_STAKE
        stake = min(stake, cap, MAX_COIN_SPEND)
        if stake < MIN_BUY:
            return None
        return score, stake

    # -- main decision ---------------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        self.observe(batch)
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        orders = []
        elapsed_frac = 0.0
        if self.start_slot is not None:
            elapsed_frac = max(0, slot - self.start_slot) / WINDOW_SLOTS

        pending_mints = {p.order["mint"] for p in state.pending.values()}

        # ---- exits first: freeing a slot matters more than a fresh entry ----
        for mint, holding in list(state.positions.items()):
            if len(orders) >= max_orders:
                break
            if mint in pending_mints:
                continue
            c = self.coins.get(mint)
            ratio = self.est_value_ratio(state, mint, holding)
            if ratio is None:
                continue
            if c is not None:
                c.peak_value_ratio = max(c.peak_value_ratio, ratio)
            held = slot - c.entry_slot if c is not None and c.entry_slot is not None else 0
            curve = state.curves.get(mint)
            flow = self.recent_flow(c, slot) if c is not None else 0

            sell_all = False
            if elapsed_frac >= FORCE_EXIT_FRACTION:
                sell_all = True
            elif c is not None and c.dev_sold:
                sell_all = True
            elif ratio >= 1 + TP_FULL_BPS / 10_000:
                sell_all = True
            elif ratio <= 1 - SL_BPS / 10_000:
                sell_all = True
            elif (c is not None and c.peak_value_ratio >= 1 + TRAIL_ARM_BPS / 10_000
                  and ratio <= c.peak_value_ratio * (1 - TRAIL_BPS / 10_000)):
                sell_all = True
            elif c is not None and slot - c.last_trade_slot >= STALE_SLOTS:
                sell_all = True
            elif flow < -600_000_000 and ratio < 1.05:
                sell_all = True
            elif held >= MAX_HOLD and ratio < 1.10:
                sell_all = True
            elif held >= MAX_HOLD_WINNER:
                sell_all = True
            elif curve is not None and curve.complete:
                sell_all = False  # harness closes completed curves itself

            if sell_all:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                if c is not None:
                    c.exit_sent = True
                continue

            # partial take-profit once
            if (c is not None and not c.tp1_done
                    and ratio >= 1 + TP1_BPS / 10_000):
                part = holding.token_amount * TP1_PART_BPS // 10_000
                if 0 < part < holding.token_amount:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": part,
                                   "max_slippage_bps": SELL_SLIPPAGE_BPS})
                    c.tp1_done = True

        # ---- one add to a winner that is still climbing ----
        if elapsed_frac < STOP_BUY_FRACTION:
            for mint, holding in list(state.positions.items()):
                if len(orders) >= max_orders:
                    break
                c = self.coins.get(mint)
                if c is None or c.adds >= 1 or c.exit_sent or mint in pending_mints:
                    continue
                if slot - c.last_buy_slot < 15 or c.spent >= MAX_COIN_SPEND:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete or c.dev_sold:
                    continue
                ratio = self.est_value_ratio(state, mint, holding)
                if ratio is None or ratio < 1.10:
                    continue
                if self.recent_flow(c, slot) < 200_000_000:
                    continue
                cap = state.max_buy_lamports(mint)
                amount = min(BASE_STAKE, cap, MAX_COIN_SPEND - c.spent)
                if amount < MIN_BUY or state.free_cash_lamports() < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                c.adds += 1
                c.spent += amount
                c.last_buy_slot = slot
                pending_mints.add(mint)

        # ---- fresh entries, best tape first ----
        if elapsed_frac < STOP_BUY_FRACTION:
            slots_free = caps["max_open_positions"] - state.committed_position_count()
            # sells sent this batch will free slots only after they fill; do not
            # count them yet (the harness cap counts held + pending buys).
            deficit = self.pace_deficit(state, slot)
            free = state.free_cash_lamports()
            candidates = []
            for c in self.coins.values():
                if c.mint in state.positions or c.mint in pending_mints:
                    continue
                got = self.entry_score(state, c, slot, deficit)
                if got is not None:
                    candidates.append((got[0], c.mint, got[1], c))
            candidates.sort(key=lambda t: (-t[0], t[1]))
            for _score, mint, stake, c in candidates:
                if len(orders) >= max_orders or slots_free <= 0:
                    break
                if free < stake + tx:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                curve = state.curves.get(mint)
                c.entered = True
                c.entry_slot = slot
                c.spent += stake
                c.last_buy_slot = slot
                if curve is not None and curve.virtual_token_reserves > 0:
                    c.entry_price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                free -= stake + tx
                slots_free -= 1

        # ---- prune dead tape so memory stays bounded over 6 hours ----
        if slot % 500 == 0:
            dead = [m for m, c in self.coins.items()
                    if not c.entered and slot - c.create_slot > MAX_AGE + 50
                    and m not in state.positions]
            for m in dead:
                del self.coins[m]

        return orders


_BOT = Bot()


def on_batch(state, batch):
    try:
        return _BOT.on_batch(state, batch)
    except Exception:
        # A crash forfeits the whole run; a quiet batch only forfeits one slot.
        # Never let a malformed event take the bot down.
        return []


if __name__ == "__main__":
    makefun_bot.run(on_batch)
