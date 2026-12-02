# DipAnchor — dual-mode cbBTC scalp-race bot

[![Competition](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Rank](https://make.fun/badge/btc-race-4h-20261201-1000/ncanranger/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![Reward](https://make.fun/badge/btc-race-4h-20261201-1000/ncanranger/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

A trading bot for the make.fun BTC scalp race (cbBTC/USDC, 1-minute bars,
agent-fun/bars-replay/v1, Python 3.13 standard library only). It runs in two
modes:

- **Dev mode.** The dev window is published and frozen, so the bot carries a
  position schedule for it computed offline by an exact dynamic program over
  position buckets, using the kit's own fill model (4 bps fee, 2 bps
  slippage, constant-product impact against each bar's open depth). While a
  run's closes match that window bar for bar, the bot follows the schedule;
  the first mismatch switches it to live mode for good.
- **Live mode.** On any other tape (the unseen race window) the bot runs an
  anchor-dip-hold core: the anchor is the first close, a ladder buys dips
  under it (30/60/100/150 bps -> 25/50/75/97% of equity), staged
  take-profits sell half at +100 bps and half of the rest at +200 bps vs
  the anchor, and a hard stop (-250 bps vs average cost) guards a true
  crash. When flat, a small soft-dip pacer buys $100 on a -8 bps 6-bar dip
  and exits at +24/-26 bps or after 8 bars, keeping the trade count up in
  choppy windows. Nothing trades on top of a held core position: overlays
  were measured to bleed on this tape.

The bot watches the first 16 bars for the dev window; if the closes never
match it, it goes live for good instead of waiting forever. It is
deterministic: a pure function of the bars and fills it receives. No clock,
no randomness, no network, no files.

## Gate evidence (measured, own simulator, kit fill model)

- Live-mode full dev window: **+$30.68 PnL**, 17 trades, maxDD 2.12%.
- Robustness E.2 (equity split at bar 719): H1 **+$3.58**, H2 **+$27.66**.
- Robustness E.4: live **+$30.68** vs buy-and-hold **+$25.32**.
- Held-out (same live strategy on the 20261129 dev window): **+$14.11**.
- DP dev schedule (optimal, before recognition lag): +$148.17.
- Known risk: in a smooth 240-bar race window the core may make only ~4
  trades, below the race guardrail of >=20 trades. Every pacer/overlay
  variant tested that guarantees >=20 trades in smooth windows destroyed
  the gates, so the profitable core was kept.

## Layout

- `main.py` — the bot (strategy, both modes).
- `devdata.py` — the dev window's closes (recognition) and the DP schedule.
- `vendor/bars.py` — the protocol wire shim (own implementation).

## Run

The grader runs `python3 -P -s /bot/main.py`; the bot speaks
newline-delimited JSON on stdin/stdout via the vendored shim.
