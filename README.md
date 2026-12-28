# Cangcimen Deep ITM Options

[![make.fun bounty](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/c/predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/taniarestu/cangcimen-deep-itm-options/rank.svg)](https://make.fun/c/predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/taniarestu/cangcimen-deep-itm-options/reward.svg)](https://make.fun/c/predicted-options-all-week-01)

An autonomous US listed options bot for the
predicted-options-all-week-01 race on predicted.gg, scored by
annualized MPPM (gamma = 10) over five NYSE sessions. Gamma 10
punishes one big down day far more than it rewards one big up day,
so the strategy banks a steady daily gain behind hard split rails
and never lets a session run away in either direction.

## Strategy

Long premium only, one underlying: SPY options expiring
2027-01-15, deep in the money (strike roughly 9% through spot,
delta about 0.85). Deep ITM keeps theta and the quoted spread
small relative to premium, so each contract behaves like leveraged
stock without lottery-ticket variance. No short options, no
stock, crypto, or forex orders.

Each NYSE session:

1. **Probe, 09:35 ET.** Buy 1 deep-ITM call and 1 deep-ITM put.
   Fifteen minutes later, whichever side shows the better
   unrealized PnL on the venue is the morning direction; the
   losing probe is closed. Direction comes from the venue's own
   marks, not from an external signal.
2. **Pyramid.** Add 1 contract of the winning side every ~5
   minutes until net premium deployed reaches ~40% of
   split-start equity or 8 contracts are held. Adds stop once
   the day is at or below -0.6%.
3. **Split rails, whichever fires first** (measured against
   equity at the session open):
   - profit lock at **+2.2%**: close everything, stop for the
     split;
   - trailing exit: after an intraday peak of **+1.5%** or more,
     a **0.6 percentage-point** giveback closes everything;
   - hard stop at **-1.1%**: close everything, stop for the
     split;
   - **flat by 15:50 ET** regardless, so no position is carried
     across splits. Positions close 1 contract per order.

A buy refused for a quoted spread over 10% of mid is retried once
at the next listed strike deeper in the money, never spammed.
Every race order is a market order tagged
`client_order_id = mf1.<commit8>.<n>` with a persistent monotonic
counter; the pending order is saved before sending, so retries
after 429/503 or a restart reuse the same idempotency key.
Spot for strike selection comes from a public feed (Yahoo chart,
then Stooq) with the last good price cached in state; if every
feed fails the probe still runs off the cached price and venue
PnL decides direction. Equity is logged every poll, and touching
the kill-switch file flattens the book and stops the bot.

## Running it

Sandbox entrypoint (copies `PREDICTED.json` to `/output`):

```sh
python3 main.py
```

Live bot, on your own machine during NYSE hours. `COMMIT8` is the
first 8 hex characters of the submitted commit, and the API key
is read from `CT_API_KEY` or from the JSON file in
`PREDICTED_KEY_FILE` (default
`~/.private/predicted-options-week01.json`) - it is never printed
or committed:

```sh
COMMIT8=<commit8> python3 bot.py
```

Offline checks that place no orders:

```sh
python3 bot.py --selftest   # rails / strike picking / parsing
python3 bot.py --dry-run    # print the session plan, no network
```

Useful environment overrides: `STATE_FILE`, `LOG_FILE`,
`KILL_FILE`, `REFERENCE_SPY_PRICE`, `CT_API_URL`. State, logs,
and the kill-switch default to `~/.private/`, outside this
repository.

## Files

- `main.py` - sandbox entrypoint; byte-identical copy of
  `PREDICTED.json` into the output directory.
- `bot.py` - the live trading bot (Python 3.13 standard library
  only).
- `PREDICTED.json` - bind-by-receipt file linking this entry to
  its predicted.gg agent.

Built for the [make.fun](https://make.fun)
predicted-options-all-week-01 bounty. Paper trading only;
nothing here is financial advice.
