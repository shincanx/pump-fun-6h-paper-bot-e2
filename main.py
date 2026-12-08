#!/usr/bin/env python3
"""Clean-Launch Sniper + Heavy Pyramid — pump.fun 6h paper bot.

Strategy (deterministic, stdlib only, speaks agent-fun/replay/v2 on stdin/stdout):

  SNIPE — a coin becomes a candidate on its CreateEvent. It is bought once, and
  only once, when its launch proves clean: at least MIN_BUYERS distinct buyers
  have bought, no single buyer took more than MAX_TOP_SHARE of the early buy
  SOL, the creator took at most MAX_CREATOR_SHARE, and the price has not already
  run more than MAX_EARLY_MULT from its first trade. The first buy is small
  (STAKE, capped at 1% of the coin's real SOL reserve, the harness cap).

  PYRAMID — while a held coin keeps rising, the bot adds to it on every batch:
  each add needs the price at least ADD_MIN_RISE above the last add price, the
  coin still in profit and within 5% of its peak. Adds are capped per order
  (ADD_SIZE) and per position (MAX_POS_COST), so a real runner compounds into a
  multi-SOL position while a fake-out never gets a second cheque.

  EXIT — bank half at +100% (BANK_PCT), trail the rest 15% below its peak
  (TRAIL), hard stop 6% below entry (HARD_STOP), and a 150-slot timeout
  (TIMEOUT). Sells use wide-open slippage: in a free-fall a tight sell is
  rejected and the rug eats the whole position; a wide sell always fills.
  A launch that fails a cleanliness filter is decided at once and never
  retried: re-checking it every batch tripled the coins traded but the extra
  breadth lost money after fees, and letting a closed coin re-enter bought
  tops. One clean decision per coin keeps the book small and the fees low.

Everything is decided from the batch in front of the bot (hello, batch, orders,
slot): no clock, no randomness, no environment, no network. Iteration order is
insertion order everywhere, so two runs produce byte-identical replies.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000

# --- strategy parameters (tuned on the dev window; see README) ---
MIN_BUYERS = 6            # distinct buyers before a launch counts as clean
MAX_TOP_SHARE = 0.30      # no single early buyer above 30% of early buy SOL
MAX_CREATOR_SHARE = 0.25  # creator's own early buys at most 25% of buy SOL
MAX_EARLY_MULT = 2.0      # skip launches that already ran >2x from first trade
MAX_AGE_SLOTS = 40        # only snipe coins this fresh (slots since CreateEvent)
STAKE_LAMPORTS = 30_000_000          # 0.03 SOL first buy (before the 1% cap)
MIN_FIRST_BUY = 1_000_000            # 0.001 SOL: smaller first buys are skipped
ADD_MIN_RISE = 0.02       # add only when price is 2% above the last add price
ADD_SIZE_LAMPORTS = 300_000_000     # 0.30 SOL max per pyramid add
MAX_POS_COST = 4_000_000_000        # 4 SOL max cost basis per position
MAX_ADDS = 40             # cap on pyramid adds per position
BANK_PCT = 1.00           # bank half the tokens at +100%
TRAIL = 0.15              # trailing stop: 15% below the position peak
HARD_STOP = 0.06          # hard stop: 6% below entry price
TIMEOUT_SLOTS = 150       # flatten a position this old
TAKE_PROFIT_ALL = 10.0    # flatten everything at +1000% (safety valve)
MAX_SLIPPAGE_BPS = 10_000  # wide open: never let slippage reject an order

MAX_OPEN_POSITIONS = 5    # from hello.caps; read live, this is the fallback


class Coin:
    """Early-flow state for one mint, tracked from its CreateEvent."""

    __slots__ = ("mint", "create_slot", "creator", "first_price", "last_price",
                 "real_quote", "buyers", "buy_sol", "creator_buy", "complete",
                 "decided")

    def __init__(self, mint, create_slot, creator):
        self.mint = mint
        self.create_slot = create_slot
        self.creator = creator
        self.first_price = 0.0
        self.last_price = 0.0
        self.real_quote = 0
        self.buyers = {}
        self.buy_sol = 0
        self.creator_buy = 0
        self.complete = False
        self.decided = False


class Position:
    """A held position, with the levels its exits are managed against."""

    __slots__ = ("mint", "tokens", "cost", "entry_price", "entry_slot", "peak",
                 "last_add_price", "adds", "banked")

    def __init__(self, mint, tokens, cost, entry_price, entry_slot):
        self.mint = mint
        self.tokens = tokens
        self.cost = cost
        self.entry_price = entry_price
        self.entry_slot = entry_slot
        self.peak = entry_price
        self.last_add_price = entry_price
        self.adds = 0
        self.banked = False


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.max_open = int(self.caps["max_open_positions"])
        self.max_orders = int(self.caps["max_orders_per_batch"])
        self.cap_bps = int(self.caps["max_order_bps_of_real_reserve"])
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}        # mint -> Coin, insertion ordered
        # Mints ever decided (sniped, rejected by a filter, or aged out). A
        # pruned Coin can be re-created by a later TradeEvent; this set is the
        # permanent memory that stops the bot buying the same coin twice.
        self.decided_mints = set()
        self.positions = {}    # mint -> Position
        self.pending = {}      # client_id -> order dict (sent, fill not yet seen)
        self.sell_half = {}    # mint -> factor to shrink a sell after rejections
        self.next_id = 1
        self.slot = -1

    # -- wire helpers ---------------------------------------------------
    def client_id(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def price(self, mint):
        coin = self.coins.get(mint)
        return coin.last_price if coin is not None else 0.0

    def buy_cap(self, mint):
        """Max SOL this reply may spend on this mint: 1% of real SOL reserve."""
        coin = self.coins.get(mint)
        if coin is None or coin.complete or coin.real_quote <= 0:
            return 0
        return coin.real_quote * self.cap_bps // 10_000

    def free_cash(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def committed_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    # -- batch folding --------------------------------------------------
    def apply_batch(self, batch):
        self.slot = int(batch["slot"])
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
            if fill["status"] == "filled" and fill["side"] == "buy":
                mint = fill["mint"]
                tokens = int(fill["token_amount"])
                quote = int(fill["quote_lamports"])
                pos = self.positions.get(mint)
                price = quote / tokens if tokens > 0 else 0.0
                if pos is None:
                    if tokens > 0 and price > 0:
                        self.positions[mint] = Position(
                            mint, tokens, quote, price, self.slot)
                else:
                    pos.tokens += tokens
                    pos.cost += quote
                    pos.adds += 1
                    if price > 0:
                        pos.last_add_price = price
            elif fill["status"] in ("rejected", "failed") and fill["side"] == "sell":
                mint = fill["mint"]
                self.sell_half[mint] = self.sell_half.get(mint, 1.0) * 0.5
            elif fill["status"] == "filled" and fill["side"] == "sell":
                self.sell_half.pop(fill["mint"], None)
        self.cash = int(batch["account"]["cash_lamports"])
        # positions the harness reports: drop ones it closed (complete/flatten)
        reported = {}
        for p in batch["account"]["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                reported[p["mint"]] = (tokens, int(p["cost_lamports"]))
        for mint in list(self.positions):
            if mint not in reported:
                del self.positions[mint]
        for mint, (tokens, cost) in reported.items():
            pos = self.positions.get(mint)
            if pos is not None:
                pos.tokens = tokens
                pos.cost = cost
        for mark in batch["marks"]:
            coin = self.coins.get(mark["mint"])
            if coin is None:
                coin = self.coins[mark["mint"]] = Coin(mark["mint"], self.slot, "")
                coin.decided = mark["mint"] in self.decided_mints
            vt = int(mark["virtual_token_reserves"])
            vq = int(mark["virtual_quote_reserves"])
            if vt > 0:
                coin.last_price = vq / vt
            coin.real_quote = int(mark["real_quote_reserves"])
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    coin = self.coins[mint] = Coin(mint, int(event["slot"]), event["creator"])
                    coin.decided = mint in self.decided_mints
                else:
                    coin.create_slot = int(event["slot"])
                    coin.creator = event["creator"]
                vt = int(event["virtual_token_reserves"])
                vq = int(event["virtual_sol_reserves"])
                if vt > 0:
                    # Do NOT set first_price here: the create reserves are the
                    # pre-trade quote (every curve starts at the same price) and
                    # the first trade alone jumps ~25% above it, which made the
                    # early-mult filter reject the fastest rockets. first_price
                    # is set from the first TradeEvent instead (see below).
                    coin.last_price = vq / vt
                coin.real_quote = 0
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    coin = self.coins[mint] = Coin(mint, int(event["slot"]), event["creator"])
                    coin.decided = mint in self.decided_mints
                vt = int(event["virtual_token_reserves"])
                vq = int(event["virtual_sol_reserves"])
                if vt > 0:
                    price = vq / vt
                    if coin.first_price <= 0:
                        # First executable price: the baseline for the early-mult
                        # filter and for momentum, not the pre-trade create quote.
                        coin.first_price = price
                    coin.last_price = price
                coin.real_quote = int(event["real_sol_reserves"])
                if event["is_buy"]:
                    user = event["user"]
                    sol = int(event["sol_amount"])
                    coin.buyers[user] = coin.buyers.get(user, 0) + sol
                    coin.buy_sol += sol
                    if user == coin.creator:
                        coin.creator_buy += sol
            else:  # CompleteEvent
                coin = self.coins.get(mint)
                if coin is None:
                    coin = self.coins[mint] = Coin(mint, int(event["slot"]), "")
                coin.complete = True
        self.prune()

    def prune(self):
        """Drop coins that can never trigger again: decided, old, complete, unheld."""
        cutoff = self.slot - MAX_AGE_SLOTS - 10
        for mint in list(self.coins):
            coin = self.coins[mint]
            if mint in self.positions:
                continue
            if coin.complete and mint not in self.positions:
                if coin.decided or coin.create_slot < cutoff:
                    del self.coins[mint]
            elif coin.decided and coin.create_slot < cutoff:
                del self.coins[mint]

    def mark_decided(self, mint):
        self.decided_mints.add(mint)
        coin = self.coins.get(mint)
        if coin is not None:
            coin.decided = True

    # -- decisions ------------------------------------------------------
    def decide(self):
        orders = []

        def push(order):
            if len(orders) >= self.max_orders:
                return False
            order["client_id"] = self.client_id()
            orders.append(order)
            self.pending[order["client_id"]] = order
            return True

        # 1. exits: bank, trailing stop, hard stop, timeout, take-profit
        for mint, pos in list(self.positions.items()):
            price = self.price(mint)
            if price <= 0:
                continue
            if price > pos.peak:
                pos.peak = price
            factor = self.sell_half.get(mint, 1.0)
            if not pos.banked and price >= pos.entry_price * (1.0 + BANK_PCT):
                half = pos.tokens // 2
                if half > 0:
                    push({"side": "sell", "mint": mint,
                          "token_amount": str(half),
                          "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    pos.banked = True
                    continue
            if price <= pos.peak * (1.0 - TRAIL):
                amount = int(pos.tokens * factor)
                if amount > 0:
                    push({"side": "sell", "mint": mint,
                          "token_amount": str(amount),
                          "max_slippage_bps": MAX_SLIPPAGE_BPS})
                continue
            if price <= pos.entry_price * (1.0 - HARD_STOP):
                amount = int(pos.tokens * factor)
                if amount > 0:
                    push({"side": "sell", "mint": mint,
                          "token_amount": str(amount),
                          "max_slippage_bps": MAX_SLIPPAGE_BPS})
                continue
            if self.slot - pos.entry_slot >= TIMEOUT_SLOTS:
                amount = int(pos.tokens * factor)
                if amount > 0:
                    push({"side": "sell", "mint": mint,
                          "token_amount": str(amount),
                          "max_slippage_bps": MAX_SLIPPAGE_BPS})
                continue
            if price >= pos.entry_price * (1.0 + TAKE_PROFIT_ALL):
                amount = int(pos.tokens * factor)
                if amount > 0:
                    push({"side": "sell", "mint": mint,
                          "token_amount": str(amount),
                          "max_slippage_bps": MAX_SLIPPAGE_BPS})
                continue

        # 2. pyramid adds into rising winners
        for mint, pos in list(self.positions.items()):
            if len(orders) >= self.max_orders:
                break
            if any(o["mint"] == mint for o in orders):
                continue
            price = self.price(mint)
            if price <= 0 or pos.adds >= MAX_ADDS:
                continue
            if price < pos.entry_price * 1.02:
                continue
            if price < pos.last_add_price * (1.0 + ADD_MIN_RISE):
                continue
            if price < pos.peak * 0.95:
                continue
            if pos.cost >= MAX_POS_COST:
                continue
            cap = self.buy_cap(mint)
            amount = ADD_SIZE_LAMPORTS if ADD_SIZE_LAMPORTS < cap else cap
            if amount < 10_000_000:
                continue
            if self.free_cash() < amount + self.tx_fee:
                continue
            push({"side": "buy", "mint": mint,
                  "quote_lamports": str(amount),
                  "max_slippage_bps": MAX_SLIPPAGE_BPS})

        # 3. snipe fresh clean launches
        if self.committed_count() < self.max_open:
            for mint, coin in list(self.coins.items()):
                if len(orders) >= self.max_orders:
                    break
                if self.committed_count() >= self.max_open:
                    break
                if coin.decided or coin.complete or mint in self.positions:
                    continue
                age = self.slot - coin.create_slot
                if age < 1:
                    continue
                if age > MAX_AGE_SLOTS:
                    self.mark_decided(mint)
                    continue
                if len(coin.buyers) < MIN_BUYERS:
                    continue
                if coin.buy_sol <= 0:
                    continue
                top = max(coin.buyers.values()) / coin.buy_sol
                if top > MAX_TOP_SHARE:
                    self.mark_decided(mint)
                    continue
                if coin.creator_buy > MAX_CREATOR_SHARE * coin.buy_sol:
                    self.mark_decided(mint)
                    continue
                price = coin.last_price
                if price <= 0 or coin.first_price <= 0:
                    continue
                if price > coin.first_price * MAX_EARLY_MULT:
                    self.mark_decided(mint)
                    continue
                cap = self.buy_cap(mint)
                amount = STAKE_LAMPORTS if STAKE_LAMPORTS < cap else cap
                if amount < MIN_FIRST_BUY:
                    continue
                if self.free_cash() < amount + self.tx_fee:
                    continue
                if push({"side": "buy", "mint": mint,
                         "quote_lamports": str(amount),
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}):
                    self.mark_decided(mint)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise SystemExit("batch before hello")
            bot.apply_batch(msg)
            orders = bot.decide()
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return 0
        else:
            raise SystemExit("unknown message type %r" % (kind,))
    return 0


if __name__ == "__main__":
    sys.exit(main())
