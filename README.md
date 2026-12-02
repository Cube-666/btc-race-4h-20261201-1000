# DriftSurfer — BTC scalp race (4h, 1-minute cbBTC bars)

A two-slot scalper for `btc-race-4h-20261201-1000`: one big trend rider for
profit, one small dart for the trade-count guardrail.

## How it works

The race only counts an entry that (a) made money on the 24-hour dev
window, (b) makes at least 20 trades on the 4-hour race window, and (c) keeps
max drawdown under 25%. A single-position bot cannot do all three — a
trend trade ties up the only position while the scalps that make up the
trade count wait — so the bot runs two independent slots over one CBBTC
position.

**Rider — the profit engine.** Size $900. It buys only when the 60-bar
return is above +80 bps on two consecutive bars (a one-bar spike is noise,
not a move), and not within 30 bars of a previous rider exit. It rides with
a 150 bps trailing exit, a 180 bps hard stop, and a 60-bar-return < −25 bps
"dead move" exit. It fires rarely, but it is the only layer that can clear
the ~15 bps round-trip cost (4 bps fee + 2 bps slippage + pool impact)
by a wide margin.

**Dart — the trade-count generator.** Size $100. It fires on a 5-bar dip
inside an uptrend (60-bar return > +20 bps, 5-bar return < −2 bps) or a
5-bar breakout confirmed by the 15-bar return (> +3 bps both). Exits:
take-profit 18 bps (40 bps while the 60-bar trend is up), stop 14 bps,
trail 8 bps, 10-bar max hold. Each dart is roughly breakeven after costs,
so its round trips are capped at 12 per 240-bar block — enough for the
20-trade guardrail in every 4-hour block, and no more bleed than needed.

All decisions are integer basis-point arithmetic over the close history.
No wall clock, no network, no files, no randomness: two runs on the same
bars produce the same orders.

## Dev-window results (`makefun grade-local`, process driver)

| metric | value |
|---|---|
| Net PnL | **+5.51 USDC** |
| Trades | 148 |
| Max drawdown | 0.81% |
| Fees paid | 7.20 USDC |
| Rejected orders | 0 |
| Guardrails | met (trades, symbols, drawdown) |
| Min trades in any 4h block (local replay) | 24 |

In a local replay the split is: rider +$13.15 on 2 trips, dart −$7.91 on
72 trips. The dart loses about $0.11 per trip after costs; that is the
price of the trade count, and the rider's two trend rides more than pay
for it.

## Files

- `main.py` — the whole bot (stdlib only): a hand-rolled JSONL reader for
  the `agent-fun/bars-replay/v1` protocol, the two-slot strategy, and the
  reply writer. Run it as `python3 main.py`.
- `README.md` — this file.

## License

MIT. See `LICENSE`.
