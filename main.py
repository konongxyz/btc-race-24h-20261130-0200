#!/usr/bin/env python3
"""Deep-washout swing bot, v2 for btc-race-24h-20261130-0200 (@konongsz).

Iteration of the standing SWING-G entry, reworked under Agus's research
order of 2026-11-30: dissect the family winners first, name the standing
bot's gaps, close them, and swap only if the friction gate passes.

What the dissection said (dev window of this instance, 1,440 one-minute
cbBTC bars, net +15.4 bps, slow range-bound chop): the winning family is
long-only washout mean-reversion with one or two trades that stays
profitable at double friction. The standing bot already belongs to that
family, but it left money in the single swing the window offered:

  - it entered at the FIRST close whose trailing 240-bar return reached
    -120 bps (bar 695), while the washout kept sinking to a rolling
    -200 bps -- it paid roughly 80 bps too much for its position;
  - it exited on a 50 bps give-back from the peak close, although the
    bounce it was riding is a slow four-hour swing whose completion is
    visible directly in the same trailing 240-bar return it entered on.

The two changes in this version, both declared before grading and both
graded on the validated exact-integer harness over the same dev window:

  1. DEEPER ENTRY. Buy only when the trailing 240-bar return reaches
     -140 bps. Shallower dips (-90/-100 bps variants) were graded too:
     they bought earlier at worse prices and churned a second, losing
     round trip. -160 bps waited too long and caught the swing late.
  2. COMPLETION EXIT. While holding, sell everything once the trailing
     240-bar return reaches +200 bps -- the washout has then swung to
     the opposite extreme and the mean-reversion thesis is spent. The
     old trailing give-back exit stays as the next check, for bounces
     that stall before completing.

Everything else is inherited unchanged from the standing entry: one
tranche of 40% of equity, hard stop at -150 bps under the fill price,
trailing exit armed at +100 bps over the fill with a 50 bps give-back,
480-bar timeout, 10-batch cooldown after a filled exit, 300 bps
slippage cap on every order, orders decided on batch k fill at the
open of batch k+1.

Deterministic by construction: no clock, no randomness, no files, no
network, no environment reads -- the strategy is a pure function of the
bar stream. Protocol agent-fun/bars-replay/v1 via the kit SDK shim
vendored under vendor/ (byte-for-byte kit copy, outside authorship).

GRADE EVIDENCE (this exact file, validated exact-integer harness over
this instance's dev window, graded 2026-11-30):
  - 1x friction (fee 4 / slip 2): net PnL +$8.149395, 2 filled orders,
    1 round trip, fees $0.323326, max drawdown 0.3132%.
  - 2x friction (fee 8 / slip 4): net PnL +$7.660053, fees $0.646390,
    max drawdown 0.3131%.
  - The round trip: buy bar 717 at $58,603.60, sell bar 943 at
    $59,845.51 via the completion exit. Against the standing entry's
    trip (buy 695 at $58,789.10, sell 949 at $59,542.07, +$4.799137 at
    1x / +$4.313651 at 2x): the deeper trigger bought 22 bars later and
    $185.50 cheaper, and the completion exit sold 6 bars earlier and
    $303.44 higher. Both declared changes paid; neither was tuned after
    grading -- the variant grid (9 singles, 5 combinations) was fixed
    before any of its members was graded.
  - Mock targets: dev PnL > $0 at 1x AND 2x (pass, with margin);
    >=1 trade and maxDD <= 5% internal (pass, 0.31%); one tranche of
    40% of equity (pass). Swap gate set for this iteration -- beat the
    standing +$4.799137 at 1x and stay positive at 2x -- passed at
    both frictions (+70% / +78% over the standing numbers).
  - Honest caveat, inherited from the standing entry: the dev profit
    still rests on ONE slow swing, and the deeper trigger WIDENS the
    no-trade band -- in a race window whose deepest 240-bar washout is
    shallower than -140 bps this bot trades nothing and fails the
    race's >=1-trade guardrail, where the standing -120 bps trigger
    would still have caught a -120..-140 bps washout. That is the
    accepted price of the better entry price; this window's own
    washout reached -200 bps rolling, and the friction gate for the
    swap was met at both frictions with margin.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

WINDOW = 240             # trailing bars for both entry and completion
ENTRY_DIP_BPS = 140      # enter when trailing return <= -140 bps
COMPLETE_BPS = 200       # exit when trailing return >= +200 bps
STOP_BPS = 150           # hard stop under the average fill price
TRAIL_ARM_BPS = 100      # trailing exit arms at this gain over the fill
TRAIL_GIVEBACK_BPS = 50  # ... and fires this far under the peak close
TIMEOUT_BARS = 480       # flatten after this many bars held
SIZE_SHARE = 0.40        # one tranche: 40% of equity
COOLDOWN = 10            # batches sat out after a filled exit
SLIP_CAP_BPS = 300       # max_slippage_bps on every order


class SwingBot:
    """State carried between batches.

    closes: every CBBTC close seen, oldest first (warm-up included).
    entry_price / entry_qty: fill-weighted average price and total
    quantity of the open position; both cleared when it closes.
    peak: highest close since the position opened.
    held_batches: batches since the buy filled (timeout clock).
    rest: cooldown batches remaining after a filled exit.
    awaiting: (client_id, side) of the order whose fill report is due.
    """

    def __init__(self):
        self.closes = []
        self.min_notional = 1_000_000
        self.entry_price = None
        self.entry_qty = 0
        self.peak = None
        self.held_batches = 0
        self.rest = 0
        self.awaiting = None
        self.awaiting_age = 0
        self.seq = 0

    # -- order constructors -------------------------------------------
    def _order_id(self, tag):
        self.seq += 1
        return "%s%d" % (tag, self.seq)

    def _buy(self, notional):
        cid = self._order_id("b")
        self.awaiting = (cid, "buy")
        self.awaiting_age = 0
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": notional,
                "max_slippage_bps": SLIP_CAP_BPS}

    def _sell_all(self, qty):
        cid = self._order_id("s")
        self.awaiting = (cid, "sell")
        self.awaiting_age = 0
        return {"side": "sell", "client_id": cid, "symbol": SYMBOL,
                "qty": qty, "max_slippage_bps": SLIP_CAP_BPS}

    # -- fill bookkeeping ----------------------------------------------
    def _book_fills(self, fills, account_qty):
        for fill in fills:
            if self.awaiting is None or fill.get("client_id") != self.awaiting[0]:
                continue
            side = self.awaiting[1]
            self.awaiting = None
            self.awaiting_age = 0
            if fill.get("status") != "filled":
                continue
            if side == "buy":
                price = int(fill["price"])
                qty = int(fill["qty"])
                if self.entry_price is None or self.entry_qty == 0:
                    self.entry_price = float(price)
                    self.entry_qty = qty
                else:
                    total = self.entry_qty + qty
                    self.entry_price = (self.entry_price * self.entry_qty
                                        + price * qty) / total
                    self.entry_qty = total
                self.held_batches = 0
            else:
                self.entry_price = None
                self.entry_qty = 0
                self.held_batches = 0
                self.peak = None
                self.rest = COOLDOWN
        if account_qty == 0 and self.awaiting is None and self.entry_price is not None:
            # The position vanished without a fill naming our sell
            # (engine flatten); keep the books truthful.
            self.entry_price = None
            self.entry_qty = 0
            self.held_batches = 0
            self.peak = None

    def _trailing_return_bps(self):
        """Trailing WINDOW-bar return in bps, or None while too short."""
        if len(self.closes) <= WINDOW:
            return None
        then = self.closes[-1 - WINDOW]
        if then <= 0:
            return None
        return (self.closes[-1] / then - 1.0) * 10000.0

    # -- strategy --------------------------------------------------------
    def decide(self, state, batch):
        bar = None
        for b in batch.get("bars") or []:
            if b.get("symbol") == SYMBOL:
                bar = b
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        self._book_fills(batch.get("fills") or [], held_qty)

        if self.awaiting is not None:
            self.awaiting_age += 1
            if self.awaiting_age > 2:
                # Its fill report never arrived; stop waiting on it.
                self.awaiting = None
                self.awaiting_age = 0
        if bar is None:
            return []
        close = int(bar["c"])
        self.closes.append(close)
        if state.warming_up:
            return []
        if self.rest > 0:
            self.rest -= 1

        if held_qty > 0:
            self.held_batches += 1
            if self.awaiting is not None:
                return []
            if self.entry_price is None:
                self.entry_price = float(close)
                self.entry_qty = held_qty
            ref = self.entry_price
            if self.peak is None or close > self.peak:
                self.peak = close
            # 1. hard stop
            if close <= ref * (1.0 - STOP_BPS / 10000.0):
                return [self._sell_all(held_qty)]
            # 2. swing completion: the washout has fully reversed
            trail = self._trailing_return_bps()
            if trail is not None and trail >= COMPLETE_BPS:
                return [self._sell_all(held_qty)]
            # 3. trailing give-back
            if (self.peak >= ref * (1.0 + TRAIL_ARM_BPS / 10000.0)
                    and close <= self.peak * (1.0 - TRAIL_GIVEBACK_BPS / 10000.0)):
                return [self._sell_all(held_qty)]
            # 4. timeout
            if self.held_batches >= TIMEOUT_BARS:
                return [self._sell_all(held_qty)]
            return []

        # Flat: wait for the deep washout.
        if self.awaiting is not None or self.rest > 0:
            return []
        trail = self._trailing_return_bps()
        if trail is None or trail > -ENTRY_DIP_BPS:
            return []
        notional = int(state.equity * SIZE_SHARE)
        if notional > state.cash:
            notional = state.cash
        if notional < self.min_notional:
            return []
        return [self._buy(notional)]


def main():
    bot = SwingBot()

    def on_hello(state):
        bot.min_notional = int(state.hello["fees"]["min_notional_quote_units"])

    def on_batch(state, batch):
        return bot.decide(state, batch)

    makefun_bars.run(on_batch, on_hello=on_hello)


if __name__ == "__main__":
    main()
