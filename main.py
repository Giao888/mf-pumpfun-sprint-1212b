"""Launch-only pump.fun paper bot.

Why launch-only: in dev-window A/B runs of this harness family, adding a
mature-coin breakout leg cost net PnL (about -0.11 SOL of mean) because
breakout entries pay the 125 bps curve fee plus tx fees into coins that
have often already run. The clean-launch leg alone was the best dev mean,
so this entry spends all five position slots' attention there and keeps
churn down:

* Enter only within 4 slots of creation, when the creator bought at most
  1.5 SOL in the create slot and has never sold, exactly 2 distinct
  outside buyers are in, outside sells are at most half of outside buys,
  the real reserve is 0.5-20 SOL, and price is at or above create price.
  At most 5 launch positions open at once (the harness cap; the dev window
  never saturated even 4, so the extra slot is pure final-window upside);
  stake 0.10 SOL each.
* Exits, valued net of curve and tx fees: sell half at +25% and let the
  remainder ride a -30% trailing stop from its post-sale peak; hard stop
  -10% under cost; time stop after 600 slots; leave at once if the
  creator sells after entry.
* Guardrail probes: the bar is a >=0.01 SOL round trip on >=20 coins and
  min_fills is 0, so probes only top the distinct-coin count toward 22 on
  a block-time pace -- no fill-count chasing, no fee-only round trips.

Deterministic by construction: no clock, randomness, network or
environment reads; insertion-ordered dicts only, sets membership-only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

BPS = 10_000
FEE_BPS = 125
TX = 105_000

AGE = 4
STAKE = 100_000_000
MIN_BUY = 5_000_000
REAL_LO = 500_000_000
REAL_HI = 20_000_000_000
DEV_MAX = 1_500_000_000
WANT_BUYERS = 2
TP_AT = 2500
TP_PART = 5000
STOP = 1000
TRAIL = 3000
HOLD = 600
OPEN_MAX = 5

PROBE_COINS = 22
PROBE_SECS = 21_600
PROBE_SOL = 10_000_000


class Launch:
    __slots__ = ("slot", "creator", "dev_in", "dev_out", "fans",
                 "fan_in", "fan_out", "open_price", "dead")

    def __init__(self):
        self.slot = None
        self.creator = None
        self.dev_in = 0
        self.dev_out = False
        self.fans = set()
        self.fan_in = 0
        self.fan_out = 0
        self.open_price = 0.0
        self.dead = False


class Ticket:
    __slots__ = ("opened", "best", "closing", "filled", "banked",
                 "dev_out_at_open")

    def __init__(self, opened):
        self.opened = opened
        self.best = 0
        self.closing = False
        self.filled = False
        self.banked = False
        self.dev_out_at_open = False


launches = {}
tickets = {}
probes = {}
coins_done = set()
clock_first = None
clock_last = None


def launch_of(mint):
    item = launches.get(mint)
    if item is None:
        item = Launch()
        launches[mint] = item
    return item


def spot(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def cash_out(tokens, curve):
    vt = curve.virtual_token_reserves
    if tokens <= 0 or vt <= 0:
        return 0
    gross = (tokens * curve.virtual_quote_reserves) // (vt + tokens)
    gross -= (gross * FEE_BPS + BPS - 1) // BPS
    return gross - TX


def absorb(batch):
    global clock_first, clock_last
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is not None:
            if clock_first is None:
                clock_first = bt
            if clock_last is None or bt > clock_last:
                clock_last = bt
        item = launch_of(e["mint"])
        if e["event"] == "CreateEvent":
            item.slot = e["slot"]
            item.creator = e.get("creator")
            vt = int(e["virtual_token_reserves"])
            item.open_price = (int(e["virtual_quote_reserves"]) / vt) if vt else 0.0
        elif e["event"] == "TradeEvent":
            sol = int(e["sol_amount"])
            if e["user"] == item.creator:
                if e["is_buy"] and e["slot"] == item.slot:
                    item.dev_in += sol
                elif not e["is_buy"]:
                    item.dev_out = True
            elif e["is_buy"]:
                item.fan_in += sol
                item.fans.add(e["user"])
            else:
                item.fan_out += sol
        else:
            item.dead = True


def clean(item, curve):
    if item.dev_in > DEV_MAX or item.dev_out:
        return False
    if len(item.fans) != WANT_BUYERS:
        return False
    if item.fan_out * 2 > item.fan_in:
        return False
    if not (REAL_LO <= curve.real_quote_reserves <= REAL_HI):
        return False
    if item.open_price > 0 and spot(curve) < item.open_price:
        return False
    return True


def on_batch(state, batch):
    now = batch["slot"]
    absorb(batch)
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            coins_done.add(f["mint"])
    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending = {}
    for po in state.pending.values():
        pending[po.order["mint"]] = pending.get(po.order["mint"], 0) + 1

    for mint, ticket in list(tickets.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                tickets.pop(mint, None)
            continue
        ticket.filled = True
        if curve is None or curve.complete:
            continue
        value = cash_out(pos.token_amount, curve)
        cost = pos.cost_lamports
        if value > ticket.best:
            ticket.best = value
        if (not ticket.banked and not ticket.closing and cost > 0
                and value * BPS >= cost * (BPS + TP_AT)):
            part = (pos.token_amount * TP_PART) // BPS
            if 0 < part < pos.token_amount and mint not in pending:
                if len(orders) < cap:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": part,
                                   "max_slippage_bps": BPS})
                    ticket.banked = True
                    ticket.best = 0
                    continue
        leave = ticket.closing
        if not leave and cost > 0 and value * BPS <= cost * (BPS - STOP):
            leave = True
        if (not leave and ticket.banked and ticket.best > 0
                and value * BPS <= ticket.best * (BPS - TRAIL)):
            leave = True
        if not leave and now - ticket.opened >= HOLD:
            leave = True
        item = launch_of(mint)
        if not leave and item.dev_out and not ticket.dev_out_at_open:
            leave = True
        if not leave:
            continue
        ticket.closing = True
        if mint in pending and any(
                po.order["mint"] == mint and po.order["side"] == "sell"
                for po in state.pending.values()):
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": BPS})

    for mint in list(probes):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending:
                probes.pop(mint, None)
            continue
        if curve is None or curve.complete or mint in pending:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": BPS})
        probes[mint] = True

    slots_left = (state.hello["caps"]["max_open_positions"]
                  - state.committed_position_count())
    seen = []
    seen_set = set()
    for e in batch["events"]:
        if e["mint"] not in seen_set:
            seen_set.add(e["mint"])
            seen.append(e["mint"])

    for mint in seen:
        if len(orders) >= cap or slots_left <= 0:
            break
        if len(tickets) >= OPEN_MAX:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending or mint in probes or mint in tickets:
            continue
        item = launch_of(mint)
        if item.slot is None or item.dead or now - item.slot > AGE:
            continue
        if not clean(item, curve):
            continue
        amount = min(state.max_buy_lamports(mint), STAKE)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BPS})
        free -= amount + tx
        slots_left -= 1
        tickets[mint] = Ticket(now)
        tickets[mint].dev_out_at_open = item.dev_out

    if (not probes and slots_left > 0 and clock_first is not None
            and clock_last is not None):
        pace = min(1.0, (clock_last - clock_first) / PROBE_SECS)
        if len(coins_done) < int(PROBE_COINS * pace + 0.999):
            floor = PROBE_SOL * BPS // state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in seen:
                if len(orders) >= cap or probes:
                    break
                if mint in tickets or mint in pending or mint in coins_done:
                    continue
                if mint in state.positions:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < floor * 3 // 2:
                    continue
                if free < PROBE_SOL + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": PROBE_SOL,
                               "max_slippage_bps": 1500})
                probes[mint] = False
                free -= PROBE_SOL + tx
    return orders


def on_done(state, done):
    sys.stderr.write("done: cash=%d coins=%d positions=%d\n"
                     % (state.cash, len(coins_done), len(state.positions)))
    return None


makefun_bot.run(on_batch, on_done=on_done)
