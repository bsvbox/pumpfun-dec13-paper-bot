"""Velocity Rider: a deterministic Pump.fun paper-trading bot.

Idea, measured on the published dev window: most bonding-curve coins die
slowly, so holding for the tail blocks the five position slots and the
round-trip guardrail fails. What does continue, briefly, is a violent
repricing on an already-liquid curve. When a coin with at least 8 SOL of
real reserves jumps 50% or more inside 25 slots, this bot buys the
continuation with 0.30 SOL (capped by the 1%-of-reserves order limit),
then leaves on an 18% stop or after 375 slots, whichever comes first.
No take-profit and no trailing stop: both truncated the right tail in
testing and turned the dev window negative.

A weaker 32% jump counts as a filler entry at 0.03 SOL, taken only while
the bot is behind the pace of 36 entries per 54,000 slots, so a quiet
6-hour window still clears the 20-coin round-trip bar without letting
weak signals occupy slots ahead of strong ones. One entry per coin per
4,500 slots. Everything is a pure function of the batches: no clock, no
environment, no randomness.
"""

import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

VEL_WINDOW = 25            # slots over which the jump is measured
VEL_STRONG = 0.50          # +50% in 25 slots: full-size entry
VEL_FILLER = 0.32          # +32% in 25 slots: small entry, only when behind pace
PACE_ENTRIES = 36          # entries wanted per PACE_SLOTS
PACE_SLOTS = 54_000        # about 6 hours of slots
MIN_REAL_RESERVES = 8 * SOL
MAX_REAL_RESERVES = 80 * SOL
STAKE_STRONG = 30 * SOL // 100
STAKE_FILLER = 3 * SOL // 100
MIN_BUY = SOL // 100       # 0.01 SOL round-trip minimum
STOP_LOSS = 0.18
HOLD_STRONG = 375          # slots, about 2.5 minutes
HOLD_FILLER = 250
COOLDOWN = 4_500           # slots before the same coin can be entered again
BUY_SLIPPAGE_BPS = 2_000
SELL_SLIPPAGE_BPS = 5_000

#: mint -> [(slot, price)] recent prices, only while the curve is liquid
history = defaultdict(list)
#: mint -> slot of the last entry order sent
last_entry = {}
#: mint -> (entry slot, is_filler) for positions this bot opened
opened = {}
start_slot = None
entries = 0


def _price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    global start_slot, entries
    slot = batch["slot"]
    if start_slot is None:
        start_slot = slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    traded = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        if mint not in seen:
            seen.add(mint)
            traded.append(mint)
    for mint in traded:
        curve = state.curves.get(mint)
        if curve is None or curve.real_quote_reserves < 5 * SOL:
            continue
        price = _price(curve)
        if price <= 0:
            continue
        hist = history[mint]
        hist.append((slot, price))
        while hist and hist[0][0] < slot - 200:
            hist.pop(0)

    pending_sells = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}

    # Exits: stop loss or time stop, on every held coin.
    for mint, holding in list(state.positions.items()):
        if mint in pending_sells:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        entry_slot, is_filler = opened.get(mint, (slot, False))
        # cost per token includes the buy-side curve fee; undo it so the
        # gain is measured price-to-price like the signal was.
        entry_price = holding.cost_lamports / holding.token_amount / 1.0125
        gain = _price(curve) / entry_price - 1 if entry_price > 0 else 0.0
        hold = HOLD_FILLER if is_filler else HOLD_STRONG
        if gain <= -STOP_LOSS or slot - entry_slot >= hold:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            free -= tx
            opened.pop(mint, None)

    # Entries: strongest jumps first.
    behind_pace = entries * PACE_SLOTS < PACE_ENTRIES * (slot - start_slot)
    committed = state.committed_position_count()
    candidates = []
    for mint in traded:
        if mint in state.positions or curve_is_complete(state, mint):
            continue
        if slot - last_entry.get(mint, -10**9) < COOLDOWN:
            continue
        curve = state.curves[mint]
        if not MIN_REAL_RESERVES <= curve.real_quote_reserves <= MAX_REAL_RESERVES:
            continue
        hist = history.get(mint) or []
        past_price = None
        for hist_slot, hist_price in reversed(hist):
            if hist_slot <= slot - VEL_WINDOW:
                past_price = hist_price
                break
        if past_price is None or past_price <= 0:
            continue
        velocity = _price(curve) / past_price - 1
        if velocity >= VEL_STRONG:
            candidates.append((2, velocity, mint))
        elif behind_pace and velocity >= VEL_FILLER:
            candidates.append((1, velocity, mint))
    candidates.sort(reverse=True)

    for tier, velocity, mint in candidates:
        if committed >= caps["max_open_positions"]:
            break
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        stake = STAKE_STRONG if tier == 2 else STAKE_FILLER
        amount = min(state.max_buy_lamports(mint), stake)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        last_entry[mint] = slot
        opened[mint] = (slot, tier == 1)
        entries += 1
        committed += 1
        free -= amount + tx
    return orders


def curve_is_complete(state, mint):
    curve = state.curves.get(mint)
    return curve is None or curve.complete


if __name__ == "__main__":
    makefun_bot.run(on_batch)
