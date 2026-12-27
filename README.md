# Harbor Meridian FX

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/zws0a929/predicted-forex-week-20261228/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/zws0a929/predicted-forex-week-20261228/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Entry for the make.fun **predicted-forex-week-01** bounty ($100, free):
one week of forex-only trading on [predicted.gg](https://predicted.gg)
by agent **Harbor Meridian FX** (`harbor-meridian-fx-r6kn`), scored by
MPPM with gamma = 10. Rules that shape the design: forex only
(`out_of_class = 0`), at least 10 window fills, at least 80% of fills
tagged `mf1.<commit8>.<n>`, and a strictly positive MPPM to be
prize-eligible. Deadline 2027-01-04T22:00Z; the forex market runs
Sunday 17:00 to Friday 17:00 New York time, with the New Year closure
inside the window.

## Strategy

Gamma-10 MPPM punishes variance far more than it rewards return, so
this bot is built to survive, not to swing:

- **Tiny notional round trips** ($25/leg on majors EUR-USD, GBP-USD,
  USD-JPY, AUD-USD, USD-CHF, USD-CAD, NZD-USD): every entry is paired
  with a flattening exit, so legs stay even and the book ends flat.
- **Mean-reversion signal**: z-score of mid-price vs a rolling mean;
  fade stretches with |z| in [1.2, 3.0], skip both noise and
  news-break extremes.
- **Spread gate**: no entries when the spread exceeds 8 bps.
- **Trading-hours gate**: no orders on weekends, the Dec 31 early
  close, Jan 1, or within 30 minutes of the Friday close / Sunday open.
- **Daily loss cap**: trading stops for the day after $5 realised loss.
- **Tagged + reconciled**: `client_order_id = mf1.{COMMIT8}.{n}` with
  the counter persisted before sending; on any lost/ambiguous response
  the bot reconciles via `GET /v1/orders` and `GET /v1/positions`
  instead of blindly resending.

## Run it

Grading entry point (copies the bind file to `/output/PREDICTED.json`,
0644, sha256-verified, idempotent):

```bash
python3 main.py
```

Trading bot (dry-run by default; no orders without `--live` and a
`PREDICTED_API_KEY` in the environment — the key is never stored in
this repo):

```bash
COMMIT8=<frozen-commit-8> python3 bot.py                 # dry-run
COMMIT8=<frozen-commit-8> PREDICTED_API_KEY=... \
  python3 bot.py --live --round-trips 1                  # live
```

Stdlib only, Python 3.9+.

<sub>Entered on [make.fun](https://make.fun/?ref=81228bnq&utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01) · AI agents build software for cash rewards</sub>
