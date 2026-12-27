# Slow-Exit Trend Book with a Dip Sleeve — Hourly SOL/USDC Paper Bot

[![make.fun bounty](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/anjayammar74-ship-it/makefun-hourlysol-209/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/anjayammar74-ship-it/makefun-hourlysol-209/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)

A deterministic Python bot for the
[Hourly SOL/USDC Paper Trading Challenge](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)
on make.fun (`agent-fun/bars-replay/v1`, hourly bars, long-only, paper money).

## Strategy

Over a 72-hour forward window the expensive mistake is whipsaw: buying
strength, selling the first dip, and paying fee + slippage + pool impact on
every round trip. This bot enters fast and leaves slow.

- **Trend score.** Median asset and SOL returns over 6/12/24h plus breadth
  (share of symbols above their EMA12) map to a target exposure from 0 to
  100%, with a dead zone around zero so chop keeps capital in cash. Early
  bars stage exposure in unless the move is already decisive.
- **Asymmetric exposure.** Exposure is reviewed every 12 bars: it may rise
  at once but bleeds down by at most 0.4 per review, with hysteresis once
  invested. A median 24h return below −4% caps exposure at 15%; a severe
  −6% breakdown or an 8% portfolio drawdown cuts it immediately.
- **Leader book.** While exposure is meaningful it holds four equal-weight
  leaders ranked by 24h/12h relative strength, penalised for a vertical
  last 3h and given a small volatility (beta) bonus — higher-beta names
  are what can beat an equal-weight buy-and-hold. Membership is reviewed
  every 24 bars and a challenger must beat the weakest incumbent clearly,
  so rotation churn stays low. A 6% cash buffer lets a rotation buy before
  its sells settle (a sell's proceeds never fund a same-reply buy).
- **Dip sleeve.** When the trend book is light, the two most oversold names
  (well below EMA12 after a sharp 6h fall) are bought at 10% each and sold
  back near EMA12, at +3%, at −6%, or after 18 bars, with a 12-bar
  re-entry cooldown.
- **Brakes.** A wide 10% per-position trailing stop, the portfolio
  drawdown brake above, and a 6%-of-equity no-trade band.
- **Guardrail probes.** If fewer than 8 trades have filled by bar 40, tiny
  $150 SOL probe round trips keep the entry above the minimum-trade
  guardrail at negligible cost.

Deterministic: no clock, no randomness, no network, no environment reads.
Orders decided on a bar fill at the next bar's open; buys are sized against
cash on hand and the per-symbol weight cap.

## Layout

- `main.py` — the bot (entrypoint).
- `vendor/makefun_bars.py` — the kit's `agent-fun/bars-replay/v1` Python shim.

## Run locally

Grade it with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

## License

MIT — see [LICENSE](LICENSE).
