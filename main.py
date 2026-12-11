"""Clean-Hands Acceleration: a deterministic pump.fun paper-trading bot.

Thesis: in a 6-hour replay the coins that keep running are usually the ones
whose creator has never sold, while a broad set of fresh buyers is still
accelerating into the curve. Most launch snipers buy the first seconds and
eat bundled dumps; most momentum bots buy any hot tape, including tapes the
creator is already exiting into. This bot only buys the intersection:

* the creator wallet has not sold a single token since the CreateEvent
  (a creator sell at any point vetoes the coin for good, and also forces an
  immediate exit if it happens while we hold);
* at least eight distinct buyers pushed net flow of at least 1 SOL into the
  curve inside the last 15 slots, with the newer half of that window
  carrying at least twice the older half (acceleration, not a single print);
* price is up 15%-150% across the window and sits within 3% of its high;
* the curve already holds 2-25 SOL of real reserve and is at least 1500
  slots old, so the launch bundle has had time to reveal itself;
* no single buyer accounts for more than 60% of the window's buy flow.

Sizing pyramids into strength only: a 0.05 SOL first buy, then 0.20 SOL
adds while net window flow stays at or above 1 SOL, up to 1.0 SOL invested.
Exits are a 20% stop against cost, a 45% trailing stop once value is at
least 5% over cost, a creator-sell exit, or a 1500-slot time limit.

Guardrail pacing: the competition ranks only entries with a round trip of
at least 0.01 SOL on at least 20 coins. A selective core may not reach 20
coins in six hours, so when filled coins lag a pace of 24 coins over the
window (by event block time), the bot opens 0.011 SOL probe round trips on
liquid curves and sells them as soon as they land. Probes cost roughly the
curve fee twice plus two tx fees; they exist so the core never has to
lower its bar just to qualify.

Deterministic: no clock, no randomness, no I/O beyond the replay protocol
(hello / batch / orders / slot are the only inputs).
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

LAMPORTS = 1_000_000_000
CURVE_FEE = 0.0125

# Entry signal.
WINDOW = 15            # slots of tape the signal reads
MIN_NET_SOL = 1.0      # net buy flow inside the window
MIN_BUYERS = 8         # distinct buyers inside the window
MIN_UP = 0.15          # price rise across the window
MAX_UP = 1.5
ACCEL = 2.0            # newer-half net >= ACCEL * older-half net
NEAR_HIGH = 0.97       # price within 3% of the window high
MAX_BUYER_SHARE = 0.6
MIN_RQ_SOL = 2.0
MAX_RQ_SOL = 25.0
MIN_AGE = 1500         # slots since CreateEvent
MAX_ENTRIES = 3        # per coin, over the run
COOLDOWN = 1000        # slots after an exit before re-entry

# Sizing and exits.
INITIAL_SOL = 0.05
ADD_SOL = 0.20
STAKE_SOL = 1.0
ADD_MIN_NET_SOL = 1.0
STOP = 0.20
TRAIL = 0.45
TRAIL_ARM = 0.05
MAX_HOLD = 1500

# Guardrail probes.
PROBE_SOL = 0.011
TARGET_COINS = 24
PACE_SECONDS = 21_600  # the final window is six hours


class Coin:
    __slots__ = ("created", "creator", "creator_sold", "tape", "entries", "last_exit")

    def __init__(self, created, creator):
        self.created = created
        self.creator = creator
        self.creator_sold = False
        self.tape = deque()  # (slot, signed_sol, user, is_buy, price)
        self.entries = 0
        self.last_exit = -10**12


class Held:
    __slots__ = ("opened", "peak_value", "invested", "exiting", "filled")

    def __init__(self, opened, invested):
        self.opened = opened
        self.peak_value = 0.0
        self.invested = invested
        self.exiting = False
        self.filled = False


coins = {}
held = {}
probes = set()
my_coins = set()
first_time = None
last_time = None


def window_stats(coin, now):
    """Net flow, buyer breadth and price shape over the last WINDOW slots."""
    mid = now - WINDOW / 2
    buy_sol = sell_sol = 0.0
    net_old = net_new = 0.0
    buyers = {}
    start_price = None
    high = 0.0
    last_price = 0.0
    for slot, signed, user, is_buy, price in coin.tape:
        if start_price is None:
            start_price = price
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += signed
            buyers[user] = buyers.get(user, 0.0) + signed
        else:
            sell_sol -= signed
        high = max(high, price)
        last_price = price
    return {
        "net": buy_sol - sell_sol,
        "net_old": net_old,
        "net_new": net_new,
        "buy_sol": buy_sol,
        "buyers": buyers,
        "start": start_price,
        "high": high,
        "last": last_price,
    }


def entry_signal(coin, now, rq_sol):
    if coin.creator_sold:
        return False
    if not (MIN_RQ_SOL <= rq_sol <= MAX_RQ_SOL):
        return False
    if coin.created is None or now - coin.created < MIN_AGE:
        return False
    s = window_stats(coin, now)
    if len(s["buyers"]) < MIN_BUYERS or s["net"] < MIN_NET_SOL:
        return False
    if not s["start"]:
        return False
    up = s["last"] / s["start"] - 1
    if not (MIN_UP <= up <= MAX_UP):
        return False
    if s["last"] < s["high"] * NEAR_HIGH:
        return False
    if s["net_new"] <= 0 or s["net_new"] < ACCEL * s["net_old"]:
        return False
    if s["buyers"] and max(s["buyers"].values()) > MAX_BUYER_SHARE * s["buy_sol"]:
        return False
    return True


def on_batch(state, batch):
    global first_time, last_time
    now = batch["slot"]
    traded = []
    for fill in batch["fills"]:
        if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
            my_coins.add(fill["mint"])
    for event in batch["events"]:
        block_time = event.get("block_time")
        if block_time is not None:
            if first_time is None:
                first_time = block_time
            last_time = max(last_time or block_time, block_time)
        mint = event["mint"]
        if event["event"] == "CreateEvent":
            coins[mint] = Coin(event["slot"], event.get("creator"))
        elif event["event"] == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = coins[mint] = Coin(None, event.get("creator"))
            sol = int(event["quote_amount"]) / LAMPORTS
            is_buy = bool(event["is_buy"])
            price = int(event["virtual_quote_reserves"]) / int(event["virtual_token_reserves"])
            coin.tape.append((event["slot"], sol if is_buy else -sol, event["user"], is_buy, price))
            while coin.tape and coin.tape[0][0] <= now - WINDOW:
                coin.tape.popleft()
            if not is_buy and event["user"] == coin.creator:
                coin.creator_sold = True
            traded.append(mint)

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx_sol = state.tx_fee_lamports() / LAMPORTS
    pending_side = {}
    for pending in state.pending.values():
        pending_side.setdefault(pending.order["mint"], set()).add(pending.order["side"])

    # Exits first: stop, trail, creator sell, or time limit.
    for mint in list(held):
        position = state.positions.get(mint)
        if position is None:
            if mint not in pending_side:
                entry = held.pop(mint)
                coin = coins.get(mint)
                if coin is not None and entry.filled:
                    coin.last_exit = now
            continue
        entry = held[mint]
        entry.filled = True
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tokens = position.token_amount
        gross = curve.virtual_quote_reserves * tokens / (curve.virtual_token_reserves + tokens)
        value = gross * (1 - CURVE_FEE) / LAMPORTS - tx_sol
        cost = position.cost_lamports / LAMPORTS
        entry.peak_value = max(entry.peak_value, value)
        coin = coins.get(mint)
        exit_now = entry.exiting
        if value < cost * (1 - STOP):
            exit_now = True
        if entry.peak_value >= cost * (1 + TRAIL_ARM) and value < entry.peak_value * (1 - TRAIL):
            exit_now = True
        if coin is not None and coin.creator_sold:
            exit_now = True
        if now - entry.opened > MAX_HOLD:
            exit_now = True
        if not exit_now or "sell" in pending_side.get(mint, ()):
            continue
        if len(orders) >= cap:
            break
        entry.exiting = True
        orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                       "max_slippage_bps": 10_000})

    # Probes sell as soon as their buy lands.
    for mint in list(probes):
        position = state.positions.get(mint)
        if position is None:
            if mint not in pending_side:
                probes.discard(mint)
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in pending_side:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": position.token_amount, "max_slippage_bps": 10_000})

    # Entries and pyramid adds.
    free_sol = state.free_cash_lamports() / LAMPORTS
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    for mint in traded:
        if len(orders) >= cap:
            break
        if mint in pending_side or mint in probes:
            continue
        curve = state.curves.get(mint)
        coin = coins.get(mint)
        if curve is None or curve.complete or coin is None:
            continue
        rq_sol = curve.real_quote_reserves / LAMPORTS
        entry = held.get(mint)
        if entry is None:
            if slots_left <= 0:
                continue
            if coin.entries >= MAX_ENTRIES or now - coin.last_exit < COOLDOWN:
                continue
            if not entry_signal(coin, now, rq_sol):
                continue
            want = INITIAL_SOL
        else:
            if entry.exiting or not entry.filled:
                continue
            if entry.invested >= STAKE_SOL - 0.01 or rq_sol > MAX_RQ_SOL:
                continue
            if coin.creator_sold:
                continue
            if window_stats(coin, now)["net"] < ADD_MIN_NET_SOL:
                continue
            want = min(ADD_SOL, STAKE_SOL - entry.invested)
        amount = min(want, state.max_buy_lamports(mint) / LAMPORTS, free_sol - tx_sol)
        if amount < 0.01:
            continue
        lamports = int(amount * LAMPORTS)
        orders.append({"side": "buy", "mint": mint, "quote_lamports": lamports,
                       "max_slippage_bps": 1500})
        free_sol -= amount + tx_sol
        if entry is None:
            held[mint] = Held(now, amount)
            coin.entries += 1
            slots_left -= 1
        else:
            entry.invested += amount

    # Guardrail pacing: probe round trips when filled coins lag the pace.
    if slots_left > 0 and not probes and first_time is not None and last_time is not None:
        pace = min(1.0, (last_time - first_time) / (PACE_SECONDS * 0.8))
        if len(my_coins) < TARGET_COINS * pace:
            for mint in traded:
                if len(orders) >= cap or mint in held or mint in my_coins:
                    continue
                if mint in pending_side or mint in state.positions:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < 1.5 * LAMPORTS:
                    continue
                if free_sol < PROBE_SOL + 2 * tx_sol:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(PROBE_SOL * LAMPORTS),
                               "max_slippage_bps": 1500})
                probes.add(mint)
                break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
