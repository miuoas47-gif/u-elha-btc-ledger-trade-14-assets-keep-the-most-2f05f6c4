# Strategy: BTC-denominated trend rotation

## Goal

Start with 1 BTC of paper money, trade ETH, SOL and RAY (each quoted in
BTC on 15-minute candles), and finish with as much BTC as possible while
keeping the worst drawdown shallow. The score is

    score = final BTC x (1 - worst drawdown)

so a 2% drawdown costs as much as 2% of final wealth. Defence matters as
much as offence: the bot would rather sit in BTC than ride an asset down.

## Costs

Every fill pays a 0.3% fee and fills at the *next* candle's open, one step
after the decision. A round trip therefore costs about 0.6% plus the
one-step lag. A trade must expect to clear that hurdle, which rules out
scalping noise on 15-minute bars.

## Rules

The bot keeps its own exact-integer ledger (pBTC cash, positions in
10^-12 units, pending orders) mirroring the harness, so it always knows
its total holdings E (cash + positions at latest closes) and never sends
an order it cannot afford.

Per asset, on every candle close:

1. **Trend.** Fast EMA (8 steps, 2 hours) and slow EMA (24 steps,
   6 hours) of the log close in BTC terms. The asset trends up when the
   fast EMA sits above the slow EMA.
2. **Momentum.** The 16-step (4-hour) return of the BTC-quoted close.
3. **Enter** (only when not holding the asset): fast EMA above slow EMA
   by more than 0.002 log units **and** 16-step momentum above +2%.
   Buy 50% of total holdings. If cash is short (other buys pending), the
   size shrinks to what is affordable, never below the 20% minimum.
4. **Exit in full** when holding and any of these fires:
   - the fast EMA falls below the slow EMA by more than 0.001 (trend flip);
   - the 16-step momentum drops below -3%;
   - the close falls 3% below the highest close since entry (trailing
     stop, which caps the drawdown any single position can inflict).
5. **Cooldown.** After an exit, the asset cannot be re-entered for 4
   steps, which stops whipsaw re-entries on the same move.
6. **Warm-up.** No trading until 25 closes are seen, so the slow EMA is
   meaningful.
7. **Otherwise hold.** In particular, when no asset trends up, the bot
   holds BTC. Cash earns nothing, but it also loses nothing, and it
   keeps the drawdown at zero while waiting for a real trend.

## Why this shape

* All three assets are quoted in BTC, so a "trend" is a trend *against
  BTC*. Buying an asset that rises against BTC grows the BTC balance;
  selling back into BTC locks the gain in. The bot never shorts and
  never uses leverage: the only way to lose BTC is to hold an asset
  that falls against BTC, which the exits and the trailing stop cut off.
* Positions are sized at 50% of holdings, so at most two assets are
  held at once and a single bad fill cannot sink the book.
* Exits are full, not partial: a broken trend is sold outright rather
  than averaged down, because the fee makes partial exits expensive
  and the score punishes drawdown directly.

## Practice-window result

On the kit's practice window (2026-12-01 00:15Z to 2026-12-04 00:00Z,
288 steps), graded locally with the kit's own grader
(`node cli/makefun.mjs grade-local --kit . --bot <repo> --driver process`),
this bot scores **1.047190037849 BTC** (final BTC 1.069450019961, worst
drawdown 20814 millionths = 2.0814%) over 8 filled trades, with 0 of 864
decisions rejected and the L1 regrade reproduced byte for byte.
Parameters were picked in the flat, robust region of a grid search
(neighbouring settings score within ~0.005 BTC), not at a sharp peak, so
the behaviour should carry to the unseen final window rather than being
fitted to the practice one.
