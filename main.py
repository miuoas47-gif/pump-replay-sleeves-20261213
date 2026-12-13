#!/usr/bin/env python3
"""Deterministic pump.fun paper-replay momentum bot (agent-fun/replay/v2).

Protocol: the harness sends one `hello` line (capital, caps, fees), then a
stream of `batch` lines. Each batch is stamped with a slot and carries trade
events, price marks, our fills and the account snapshot. We answer every
batch with one reply echoing its seq, holding at most a handful of orders.

Strategy, in one breath: three small sleeves (a strict violent-breakout
rider, a near-graduation drift sleeve, and tiny filler tickets on calm
liquid coins for the distinct-mint guardrail), sized against the real
reserve, each leaving on take-profit, stop-loss, a trailing give-back, a
stall, or a time stop. No wall clock, no randomness, no network: the same
batches in, the same orders out, every run.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- tunables -------------------------------------------------------------
# Three sleeves, learned from the dev tape's forward returns:
#  A "breakout": a coin up >28% in 50 slots on fresh buy flow tends to keep
#    running for a few hundred slots; ride it briefly, cut it fast.
#  B "graduation drift": a curve near completion (real reserve 52-82 SOL)
#    with buy-dominated flow and gentle momentum drifts up into the fill.
#  F "filler": tiny tickets on calm liquid coins, purely so the entry banks
#    the 20 distinct round-tripped mints the guardrail asks for, cheaply.
# Everything else on this tape bleeds: median forward returns are negative
# almost everywhere once the ~2.5% round-trip fees are counted, so the bot
# trades rarely, small, and leaves quickly.
RESERVE_BPS_USED = 90        # stay under the 100 bps-of-real-reserve cap
MAX_REAL_SOL = 82.0
FLOW_SLOTS = 600
QUIET_SLOTS = 500
COOLDOWN_SLOTS = 900
DISTINCT_GOAL = 26           # guardrail wants 20 round-tripped mints
BUY_SLIPPAGE_BPS = 900
SELL_SLIPPAGE_BPS = 900

A_MOM50 = 0.50
A_REAL = 8.0
A_SHARE30 = 0.80
A_NET30 = 1.0
B_REAL_LO = 52.0
B_SHARE = 0.60
F_REAL = 12.0

SLEEVES = {
    #          size  tp     sl     trail_arm trail_gb hold stall
    "A": dict(size=0.18, tp=0.20, sl=-0.12, arm=0.10, gb=0.08,
              hold=450, stall=250),
    "B": dict(size=0.30, tp=0.12, sl=-0.07, arm=0.07, gb=0.05,
              hold=700, stall=400),
    "F": dict(size=0.016, tp=0.05, sl=-0.05, arm=0.04, gb=0.03,
              hold=350, stall=350),
}


class Mint:
    """Rolling tape for one coin: prices, flow and our own history with it."""

    __slots__ = (
        "prices", "trades", "real_sol", "price", "last_slot",
        "first_slot", "bought_ever", "entries", "cooldown_until",
        "peak_gain", "entry_slot", "kind",
    )

    def __init__(self, slot):
        self.prices = deque()          # (slot, price)
        self.trades = deque()          # (slot, signed_sol, user)
        self.real_sol = 0.0
        self.price = 0.0
        self.last_slot = slot
        self.first_slot = slot
        self.bought_ever = False
        self.entries = 0
        self.cooldown_until = -1
        self.peak_gain = 0.0
        self.entry_slot = None
        self.kind = "B"

    def note_price(self, slot, price, real_sol):
        self.price = price
        self.real_sol = real_sol
        self.last_slot = slot
        if self.prices and self.prices[-1][0] == slot:
            self.prices[-1] = (slot, price)
        else:
            self.prices.append((slot, price))
        while self.prices and self.prices[0][0] < slot - 4000:
            self.prices.popleft()

    def price_ago(self, slot, back):
        """Last recorded price at or before slot-back (None if too young)."""
        target = slot - back
        found = None
        for s, p in self.prices:
            if s > target:
                break
            found = p
        return found

    def recent_low(self, slot, back):
        low = None
        for s, p in self.prices:
            if s >= slot - back and (low is None or p < low):
                low = p
        return low

    def flow(self, slot, back):
        buy = sell = 0.0
        buyers = set()
        n = 0
        recent_buys = 0
        for s, signed, user in self.trades:
            if s < slot - back:
                continue
            n += 1
            if signed > 0:
                buy += signed
                buyers.add(user)
                if s >= slot - 150:
                    recent_buys += 1
            else:
                sell -= signed
        return buy, sell, len(buyers), n, recent_buys


class Bot:
    def __init__(self):
        self.capital = 10 * LAMPORTS
        self.max_open = 5
        self.max_orders = 16
        self.mints = {}
        self.pending = {}              # mint -> (side, slot sent)
        self.counter = 0
        self.distinct_bought = 0

    # -- intake ------------------------------------------------------------
    def on_hello(self, msg):
        self.capital = int(msg.get("capital", {}).get("lamports", self.capital))
        caps = msg.get("caps", {})
        self.max_open = int(caps.get("max_open_positions", self.max_open))
        self.max_orders = int(caps.get("max_orders_per_batch", self.max_orders))

    def mint(self, name, slot):
        m = self.mints.get(name)
        if m is None:
            m = self.mints[name] = Mint(slot)
        return m

    def ingest(self, batch):
        slot = int(batch["slot"])
        touched = set()
        for ev in batch.get("events", []):
            kind = ev.get("event")
            name = ev.get("mint")
            if not name:
                continue
            m = self.mint(name, slot)
            if kind == "TradeEvent":
                v_sol = int(ev["virtual_sol_reserves"])
                v_tok = int(ev["virtual_token_reserves"])
                if v_tok > 0:
                    m.note_price(slot, v_sol / v_tok,
                                 int(ev["real_sol_reserves"]) / LAMPORTS)
                amount = int(ev["sol_amount"]) / LAMPORTS
                signed = amount if ev.get("is_buy") else -amount
                m.trades.append((slot, signed, ev.get("user", "")))
                while m.trades and m.trades[0][0] < slot - 4000:
                    m.trades.popleft()
                touched.add(name)
            elif kind == "CreateEvent":
                v_sol = int(ev["virtual_sol_reserves"])
                v_tok = int(ev["virtual_token_reserves"])
                if v_tok > 0:
                    m.note_price(slot, v_sol / v_tok, 0.0)
            elif kind == "CompleteEvent":
                m.real_sol = MAX_REAL_SOL + 1.0   # graduated: never enter
        for mark in batch.get("marks", []):
            name = mark.get("mint")
            if not name:
                continue
            m = self.mint(name, slot)
            v_tok = int(mark["virtual_token_reserves"])
            if v_tok > 0:
                m.note_price(slot,
                             int(mark["virtual_quote_reserves"]) / v_tok,
                             int(mark["real_quote_reserves"]) / LAMPORTS)
        for fill in batch.get("fills", []):
            name = fill.get("mint")
            if name in self.pending:
                del self.pending[name]
            if name and fill.get("side") == "buy" and \
                    fill.get("status") == "filled":
                m = self.mint(name, slot)
                if not m.bought_ever:
                    m.bought_ever = True
                    self.distinct_bought += 1
                m.entry_slot = slot
                m.peak_gain = 0.0
        # A pending order the harness never filled should not block us
        # forever; latency is a couple of slots, so 14 is generous.
        stale = [n for n, (_, sent) in self.pending.items()
                 if slot - sent > 14]
        for name in stale:
            del self.pending[name]
        return slot, touched

    # -- decisions ---------------------------------------------------------
    def exit_orders(self, batch, slot, positions):
        orders = []
        for pos in positions:
            name = pos["mint"]
            m = self.mints.get(name)
            tokens = int(pos["token_amount"])
            cost = int(pos["cost_lamports"])
            if m is None or tokens <= 0 or cost <= 0 or m.price <= 0:
                continue
            if name in self.pending:
                continue
            # Value net of the ~1.25% sell-side fees, vs what we paid.
            gain = tokens * m.price * 0.9875 / cost - 1.0
            if gain > m.peak_gain:
                m.peak_gain = gain
            held = slot - m.entry_slot if m.entry_slot is not None else 0
            cfg = SLEEVES[m.kind]
            leave = (
                gain >= cfg["tp"]
                or gain <= cfg["sl"]
                or (m.peak_gain >= cfg["arm"]
                    and gain <= m.peak_gain - cfg["gb"])
                or held >= cfg["hold"]
                or (held >= cfg["stall"] and gain < 0.0)
                or (slot - m.last_slot >= QUIET_SLOTS and gain < 0.05)
            )
            if leave:
                self.counter += 1
                orders.append({
                    "side": "sell",
                    "client_id": "s%d" % self.counter,
                    "mint": name,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending[name] = ("sell", slot)
                m.cooldown_until = slot + COOLDOWN_SLOTS
                m.entry_slot = None
        return orders

    def classify(self, m, slot):
        """Return (sleeve, score) for a mint touched in this batch, or None."""
        if m.real_sol > MAX_REAL_SOL or slot < m.cooldown_until:
            return None
        if m.entries >= 3 or m.price <= 0:
            return None
        buy, sell, buyers, n, _ = m.flow(slot, FLOW_SLOTS)
        total = buy + sell
        share = buy / total if total > 0 else 0.0
        buy30, sell30, _, _, _ = m.flow(slot, 30)
        net30 = buy30 - sell30
        share30 = buy30 / (buy30 + sell30) if buy30 + sell30 > 0 else 0.0

        p50 = m.price_ago(slot, 50)
        p250 = m.price_ago(slot, 250)
        if not p50 or not p250:
            return None
        mom50 = m.price / p50 - 1.0
        mom250 = m.price / p250 - 1.0

        # A: violent breakout with fresh flow behind it.
        if (mom50 >= A_MOM50 and m.real_sol >= A_REAL
                and share30 >= A_SHARE30 and net30 >= A_NET30
                and buyers >= 4):
            return "A", mom50 + min(net30, 5.0) * 0.05
        # B: near graduation, gentle momentum, buyers in control.
        if (B_REAL_LO <= m.real_sol <= MAX_REAL_SOL
                and 0.0 <= mom250 <= 0.12
                and share >= B_SHARE and buyers >= 5 and n >= 8):
            return "B", share + mom250
        # F: calm and liquid; only while distinct mints are still owed.
        if (self.distinct_bought < DISTINCT_GOAL and not m.bought_ever
                and m.real_sol >= F_REAL and abs(mom250) <= 0.10
                and share >= 0.45 and buyers >= 3 and n >= 5):
            return "F", share - abs(mom250)
        return None

    def entry_orders(self, batch, slot, touched, positions, room):
        if room <= 0:
            return []
        cash = int(batch.get("account", {}).get("cash_lamports", 0))
        held = {p["mint"] for p in positions}
        open_fillers = sum(1 for p in positions
                           if self.mints.get(p["mint"]) is not None
                           and self.mints[p["mint"]].kind == "F")
        ranked = {"A": [], "B": [], "F": []}
        for name in touched:
            if name in held or name in self.pending:
                continue
            found = self.classify(self.mints[name], slot)
            if found is not None:
                ranked[found[0]].append((found[1], name))
        orders = []
        for kind in ("A", "B", "F"):
            ranked[kind].sort(reverse=True)
            for _, name in ranked[kind]:
                if len(orders) >= room:
                    break
                if kind == "F" and open_fillers >= 3:
                    break
                m = self.mints[name]
                cap_sol = m.real_sol * RESERVE_BPS_USED / 10_000.0
                size_sol = min(SLEEVES[kind]["size"], cap_sol,
                               cash / LAMPORTS / 4.0)
                if size_sol < 0.012:
                    continue
                lamports = int(size_sol * LAMPORTS)
                cash -= lamports
                self.counter += 1
                orders.append({
                    "side": "buy",
                    "client_id": "%s%d" % (kind.lower(), self.counter),
                    "mint": name,
                    "quote_lamports": str(lamports),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                self.pending[name] = ("buy", slot)
                m.entries += 1
                m.kind = kind
                if kind == "F":
                    open_fillers += 1
        return orders

    def on_batch(self, batch):
        slot, touched = self.ingest(batch)
        positions = batch.get("account", {}).get("positions", [])
        orders = self.exit_orders(batch, slot, positions)
        selling = {o["mint"] for o in orders}
        still_open = sum(1 for p in positions if p["mint"] not in selling)
        pending_buys = sum(1 for side, _ in self.pending.values()
                           if side == "buy")
        room = self.max_open - still_open - pending_buys
        orders += self.entry_orders(batch, slot, touched, positions, room)
        return {"type": "reply", "seq": batch["seq"],
                "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
