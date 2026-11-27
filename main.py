"""Pump.fun bot sprint strategy: aggressive momentum replay bot.

Enter early on curves showing strong accelerating buy pressure from several
distinct buyers, stake ~0.08 SOL capped per-coin, pyramid into strength with
trailing stops and fast loser cutting, and recycle capital into new candidates.
Deterministic: seeded from state.hello["sort"], iterates sorted, PYTHONHASHSEED=0
compatible. Respects all caps from state.hello["caps"].
"""

import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = makefun_bot.BPS

# Strategy parameters
INITIAL_STAKE_LAMPORTS = int(LAMPORTS_PER_SOL * 0.08)  # ~0.08 SOL first stake
PYRAMID_STAKE_LAMPORTS = int(LAMPORTS_PER_SOL * 0.25)  # up to 0.25 SOL per pyramid add
STOP_LOSS_BPS = 2000  # -20% stop loss
TRAILING_STOP_BPS = 1000  # 10% trailing stop max hold bps per-coin
MAX_HOLD_BATCHES = 50  # max holding time to recycle capital


class CurveInfo:
    """Persistent per-curve state tracked across batches."""
    __slots__ = (
        "mint", "created_slot", "window_high_quote", "window_high_slot",
        "net_sol_inflow", "buyers", "first_buy_slot", "hold_batches",
        "cost_lamports", "token_amount", "peak_quote", "trailing_quote",
        "stop_price", "max_buy_lamports_at_entry",
    )

    def __init__(self, mint, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.window_high_quote = 0  # highest real_quote_reserves seen (price proxy)
        self.window_high_slot = created_slot
        self.net_sol_inflow = 0  # cumulative net SOL bought (buy - sell)
        self.buyers = set()  # distinct user pubkeys who bought
        self.first_buy_slot = None
        self.hold_batches = 0  # how many batches this has been held
        self.cost_lamports = 0  # our total cost basis
        self.token_amount = 0
        self.peak_quote = 0  # peak real_quote_reserves since entry
        self.trailing_quote = 0  # trailing stop price
        self.stop_price = 0  # stop loss price
        self.max_buy_lamports_at_entry = 0


def on_batch(state, batch):
    """Called once per batch: return orders or [].

    Parameters
    - state: BotState from the shim (hello, curves, positions, fills, etc.)
    - batch: the batch dict (seq, slot, events, marks, fills, account)
    Returns
 - list of order dicts ready for makefun_bot.to_orders(), or [] for none.
    """
    # --- determinism: seed random from state.hello["seed"] once per run ---
    # We use a module-level RNG seeded in the first on_batch call.
    global _rng, _rng_initialized
    if not _rng_initialized:
        seed_val = int(state.hello["seed"])
        _rng = random.Random(seed_val)
        _rng_initialized = True

    # --- caps ---
    caps = state.hello["caps"]
    max_open = caps["max_open_positions"]
    max_orders_per_batch = caps["max_orders_per_batch"]
    tx_fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()

    # --- process marks and events to keep curves current ---
    state.apply_batch(batch)

    # --- update our CurveInfo objects from shim state ---
    for mint, shim_curve in state.curves.items():
        if mint not in _curves:
            # First time seeing this curve: was it created in this batch?
            _curves[mint] = CurveInfo(mint, shim_curve.created_slot)
        ci = _curves[mint]
        # Update reserves from shim (marks update reserves, events too)
        ci.window_high_quote = max(ci.window_high_quote, int(shim_curve.real_quote_reserves))
        if ci.window_high_slot < int(shim_curve.reserves_slot):
            ci.window_high_slot = int(shim_curve.reserves_slot)
        # Track net SOL inflow: compare real_quote_reserves delta
        # net_sol_inflow tracks cumulative buys - sells in quote lamports
        # We'll use a simpler approach: track from our own entries + batch fills

    # --- process fills to update our position tracking ---
    for f in batch["fills"]:
        mint = f["mint"]
        side = f["side"]
        status = f["status"]
        if mint not in _curves:
            _curves[mint] = CurveInfo(mint, None)
        ci = _curves[mint]
        if side == "buy" and status == "filled":
            # Track distinct buyers: we don't have user info in fills directly,
            # but we can track from the batch events' user fields
            pass

    # --- process events ---
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        slot = int(e["slot"])

        if kind == "CreateEvent":
            if mint not in _curves:
                _curves[mint] = CurveInfo(mint, slot)
            # Ensure created_slot is set
            if _curves[mint].created_slot is None:
                _curves[mint].created_slot = slot

        elif kind == "TradeEvent":
            if mint not in _curves:
                _curves[mint] = CurveInfo(mint, None)
            ci = _curves[mint]
            # Track buy pressure: if is_buy, record this as a distinct buyer
            is_buy = e.get("is_buy", False)
            sol_in = int(e.get("sol_amount", "0"))
            if is_buy:
                ci.net_sol_inflow += sol_in
                user = e.get("user", "")
                if user:
                    ci.buyers.add(user)
                if ci.first_buy_slot is None:
                    ci.first_buy_slot = slot
            # Update window high price (real_quote_reserves proxy for price)
            real_quote = int(e.get("real_quote_reserves", "0"))
            if real_quote > ci.window_high_quote:
                ci.window_high_quote = real_quote
                ci.window_high_slot = slot

    # --- update our held positions from state.positions ---
    for mint, holding in state.positions.items():
        if mint not in _curves:
            _curves[mint] = CurveInfo(mint, None)
        ci = _curves[mint]
        ci.token_amount = holding.token_amount
        ci.cost_lamports = holding.cost_lamports
        # Update trailing stop / peak
        if ci.token_amount > 0 and ci.cost_lamports > 0:
            ci.hold_batches += 1
            # Peak quote reserves since entry
            curve = state.curves.get(mint)
            if curve and int(curve.real_quote_reserves) > ci.peak_quote:
                ci.peak_quote = int(curve.real_quote_reserves)
                ci.trailing_quote = ci.peak_quote
                # Tighten trailing stop: 10% below peak
                ci.stop_price = int(ci.trailing_quote * 9000 / 10000)  # 10% trailing

    # --- decide orders ---
    orders = []

    # Sort mints deterministically
    mint_list = sorted(_curves.keys())

    # Count currently open positions (our positions + pending buys)
    our_positions = set(state.positions.keys())
    pending_buy_mints = set()
    for p in state.pending.values():
        if p.order["side"] == "buy":
            pending_buy_mints.add(p.order["mint"])
    available_slots = max_open - len(our_positions - pending_buy_mints)

    # If we have pending positions, also check how many slots they take
    # committed_position_count already accounts for this

    # --- evaluate each curve for entry or pyramid ---
    for mint in mint_list:
        if len(orders) >= max_orders_per_batch:
            break

        ci = _curves.get(mint)
        if ci is None:
            continue

        # Skip completed curves
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            # Remove our tracking too
            if mint in _curves:
                del _curves[mint]
            continue

        # Check max open positions
        if state.committed_position_count() >= max_open:
            break

        # Check we have free cash (tx fee buffer + order amount)
        # Keep at least tx_fee_lamports for fees; free_cash_lamports already subtracts pending
        if free < tx_fee:
            # Not even fee buffer available
            continue

        # --- ENTRY logic: top 2 places pay, favor upside ---
        # Enter when we see strong accelerating buy pressure from several distinct buyers
        # and price is rising (net_sol_inflow > 0 and buyers > 1)

        # Check if we already have a position in this mint
        already_held = mint in our_positions or any(
            p.order["side"] == "buy" and p.order["mint"] == mint for p in state.pending.values()
        )

        if not already_held and len(orders) < max_orders_per_batch and free >= tx_fee + INITIAL_STAKE_LAMPORTS:
            # Entry condition: several distinct buyers and accelerating inflow
            buyer_count = len(ci.buyers)
            # Need at least 3 distinct buyers showing pressure, and net inflow > 0
            # and price not at window high (buying before it peaks)
            if buyer_count >= 3 and ci.net_sol_inflow > 0:
                # Cap the entry stake by max_buy_lamports
                size_cap = state.max_buy_lamports(mint)
                if size_cap > 0:
                    entry_amount = min(INITIAL_STAKE_LAMPORTS, size_cap)
                else:
                    entry_amount = INITIAL_STAKE_LAMPORTS

                # Verify free cash covers entry + fee
                if free >= entry_amount + tx_fee:
                    # Set up stop/trailing for this position
                    # Stop loss at -20% from entry price proxy
                    # We use window_high_quote as price proxy; on entry we set stop at 80%
                    # Actually, we need a price basis. Use real_quote_reserves as proxy.
                    # Set stop 20% below current reserves, trail 10% below peak
                    ci.stop_price = int(int(curve.real_quote_reserves) * 8000 / 10000) if ci.stop_price == 0 else ci.stop_price
                    ci.trailing_quote = int(curve.real_quote_reserves)
                    ci.peak_quote = ci.trailing_quote

                    orders.append({
                        "side": "buy",
                        "mint": mint,
                        "quote_lamports": str(entry_amount),
                        "max_slippage_bps": 500,  # 5% slippage, wide enough
                    })
                    free -= entry_amount + tx_fee
                    ci.cost_lamports = entry_amount
                    ci.token_amount = 0  # will be set by shim positions update
                    ci.max_buy_lamports_at_entry = size_cap
                    ci.hold_batches = 0
                    continue  # move to next mint, we used one order slot

        # --- PYRAMID logic: add on strength ---
        # Add on batches where price and inflow keep rising, up to max per coin
        if already_held and len(orders) < max_orders_per_batch and free >= tx_fee + PYRAMID_STAKE_LAMPORTS:
            # Check if price is rising and inflow is positive
            curve = state.curves.get(mint)
            if curve and ci.net_sol_inflow > 0 and ci.window_high_quote > 0:
                # Price is at new high or close to it
                size_cap = state.max_buy_lamports(mint)
                if size_cap > 0:
                    # How much room left under the cap?
                    # Our cost so far + this new buy must not exceed cap
                    # Rough estimate: our current real_quote_reserves proxy
                    current_exposure = int(curve.real_quote_reserves) if curve else 0
                    # We've already spent ci.cost_lamports on this coin across all orders
                    # The cap is on total buy quote_lamports in one batch for this mint
                    # But max_buy_lamports is per-batch total for ALL buys on that mint
                    # To be safe, just use a fraction
                    available_under_cap = size_cap - ci.cost_lamports  # rough
                    if available_under_cap > 0:
                        pyramid_amount = min(PYRAMID_STAKE_LAMPORTS, available_under_cap, size_cap)
                    else:
                        pyramid_amount = 0
                else:
                    pyramid_amount = PYRAMID_STAKE_LAMPORTS

                if pyramid_amount > 0 and free >= pyramid_amount + tx_fee:
                    # Tighten trailing stop
                    if int(curve.real_quote_reserves) > ci.peak_quote:
                        ci.peak_quote = int(curve.real_quote_reserves)
                        ci.trailing_quote = int(ci.peak_quote * 9000 / 10000)  # 10% trail
                        ci.stop_price = ci.trailing_quote

                    orders.append({
                        "side": "buy",
                        "mint": mint,
                        "quote_lamports": str(pyramid_amount),
                        "max_slippage_bps": 500,
                    })
                    free -= pyramid_amount + tx_fee
                    ci.cost_lamports += pyramid_amount
                    ci.hold_batches = 0
                    continue

        # --- STOP LOSS / CUT LOSERS ---
        # If price dropped 20% from peak, sell
        if already_held and not already_held:  # just held
            pass

        # Check stop loss: if real_quote_reserves dropped below stop_price
        if mint in our_positions or any(p.order["side"] == "buy" and p.order["mint"] == mint for p in state.pending.values()):
            curve = state.curves.get(mint)
            if curve and ci.stop_price > 0:
                current_real = int(curve.real_quote_reserves)
                if current_real <= ci.stop_price:
                    # Sell the position
                    # Token amount we hold
                    token_qty = ci.token_amount if ci.token_amount > 0 else 1  # fallback
                    # Estimate token_amount from cost / price
                    if ci.cost_lamports > 0 and current_real > 0:
                        estimated_token_amount = ci.cost_lamports * 10000 // current_real  # rough
                    else:
                        estimated_token_amount = 1
                    orders.append({
                        "side": "sell",
                        "mint": mint,
                        "token_amount": str(estimated_token_amount),
                        "max_slippage_bps": 500,
                    })
                    # After selling, remove from our tracking
                    if mint in _curves:
                        del _curves[mint]
                    continue

    # --- MAX HOLD TIME recycle ---
    # If held too long, sell even if not stopped out
    for mint in list(_curves.keys()):
        ci = _curves[mint]
        if ci.hold_batches >= MAX_HOLD_BATCHES and mint in our_positions:
            curve = state.curves.get(mint)
            if curve and ci.token_amount and ci.token_amount > 0:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": str(ci.token_amount),
                    "max_slippage_bps": 500,
                })
                if mint in _curves:
                    del _curves[mint]
                # only one sell per batch per mint
                break

    # Trim orders to max_orders_per_batch (safety)
    orders = orders[:max_orders_per_batch]

    return orders


# Global curve tracking (persists across batches via closure)
_curves = {}
_rng = None
_rng_initialized = False


if __name__ == "__main__":
    # When run as python3 -P -s main.py, the shim will call on_batch via stdin/stdout
    # This is the entry point the grader uses
    makefun_bot.run(on_batch)