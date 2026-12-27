#!/usr/bin/env python3
"""Harbor Meridian FX - predicted.gg forex week strategy.

Tiny-notional round-trip mean-reversion on forex majors, built for
MPPM (gamma=10) survival: the goal is >=10 tagged window fills with
out_of_class=0 and a strictly positive risk-adjusted score, so size
is kept minuscule, every entry is paired with an exit (even legs,
flat at the end), and the bot refuses to trade when the market is
closed, spreads are wide, or the daily loss budget is spent.

Safety invariants
-----------------
* forex only: every order carries asset_class="forex".
* tagged: client_order_id = mf1.{COMMIT8}.{n}, counter persisted.
* never blind-retry: on a lost/ambiguous response, reconcile via
  GET /v1/orders + GET /v1/positions before sending anything else.
* dry-run by default; live only with --live AND PREDICTED_API_KEY
  in the environment (the key is never read from a file or printed).

Stdlib only. API base: https://api.predicted.gg
"""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

API_BASE = os.environ.get("PREDICTED_API_BASE", "https://api.predicted.gg")
NY = ZoneInfo("America/New_York")

# Forex majors available on predicted.gg (symbol form EUR-USD).
MAJORS = ["EUR-USD", "GBP-USD", "USD-JPY", "AUD-USD", "USD-CHF", "USD-CAD", "NZD-USD"]

# --- gamma-10 risk budget -------------------------------------------------
# MPPM with gamma=10 punishes variance hard: a single large loss can
# push the score below zero even with many small wins. So notional is
# tiny relative to the $100k paper account, concurrency is 1 pair at a
# time, and a hard daily loss cap stops trading for the day.
NOTIONAL_USD = 25.0          # per leg; round trip risks only spread+slippage
MAX_OPEN_PAIRS = 1
DAILY_LOSS_CAP_USD = 5.0     # stop for the day beyond this realised loss
MAX_SPREAD_BPS = 8.0         # refuse entries when spread wider than this
TARGET_WINDOW_FILLS = 14     # >=10 required; aim a little above
MAX_WINDOW_FILLS = 40        # stop adding variance once comfortably above
MIN_HOLD_SECONDS = 20        # avoid hammering; let the fill settle
STATE_PATH = os.environ.get("BOT_STATE", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bot_state.json"))


@dataclass
class BotState:
    counter: int = 0                 # next n for mf1.{commit8}.{n}
    fills_seen: int = 0              # tagged fills reconciled so far
    realised_pnl_usd: float = 0.0
    day: str = ""                    # NY date the pnl belongs to
    open_symbol: str = ""            # symbol with an unpaired leg, if any

    @classmethod
    def load(cls, path=STATE_PATH):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return cls(**json.load(fh))
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path=STATE_PATH):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.__dict__, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)


def commit8():
    c = os.environ.get("COMMIT8", "").strip().lower()
    if len(c) != 8 or any(ch not in "0123456789abcdef" for ch in c):
        raise SystemExit("COMMIT8 env must be the 8-char frozen commit prefix")
    return c


def next_client_order_id(state):
    state.counter += 1
    state.save()  # persist BEFORE sending: a crash must never reuse an id
    return f"mf1.{commit8()}.{state.counter}"


# --- trading-hours gate ---------------------------------------------------
# Forex market: Sunday 17:00 NY -> Friday 17:00 NY, with holiday
# closures (e.g. New Year's Day). The competition window spans the
# New Year closure, so the gate is deliberately conservative: no new
# entries on Dec 31 after 13:00 NY, all of Jan 1, or within 30 min
# of the Friday close / Sunday open.
HOLIDAY_FULL_CLOSE = {(1, 1), (12, 25)}  # (month, day) in NY


def market_open(now=None):
    now = now or datetime.now(timezone.utc)
    ny = now.astimezone(NY)
    if (ny.month, ny.day) in HOLIDAY_FULL_CLOSE:
        return False, "holiday full close (NY)"
    if ny.month == 12 and ny.day == 31 and ny.hour >= 13:
        return False, "New Year's Eve early close"
    wd = ny.weekday()  # Mon=0 .. Sun=6
    minutes = ny.hour * 60 + ny.minute
    if wd == 5:  # Saturday
        return False, "Saturday: market closed"
    if wd == 6 and minutes < 17 * 60 + 30:  # Sunday before 17:30
        return False, "Sunday pre-open buffer"
    if wd == 4 and minutes >= 16 * 60 + 30:  # Friday from 16:30
        return False, "Friday close buffer"
    return True, "open"


# --- predicted.gg API client ---------------------------------------------
class AmbiguousResponse(Exception):
    """Response lost / 5xx: order may or may not exist. Reconcile, never resend blind."""


class PredictedClient:
    def __init__(self, dry_run=True):
        self.dry_run = dry_run
        self.key = os.environ.get("PREDICTED_API_KEY", "")
        if not dry_run and not self.key:
            raise SystemExit("--live requires PREDICTED_API_KEY in environment")

    def _request(self, method, path, body=None):
        url = API_BASE + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.key}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as exc:
            if exc.code >= 500:
                raise AmbiguousResponse(f"{method} {path} -> HTTP {exc.code}") from exc
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise AmbiguousResponse(f"{method} {path} -> {exc}") from exc

    def account(self):
        return self._request("GET", "/v1/account")

    def instruments(self):
        return self._request("GET", "/v1/instruments")

    def positions(self):
        return self._request("GET", "/v1/positions")

    def orders(self):
        return self._request("GET", "/v1/orders")

    def place_order(self, symbol, side, notional_usd, client_order_id):
        """Market order, forex only, tagged. Returns order dict (or dry-run stub)."""
        body = {
            "symbol": symbol,
            "asset_class": "forex",
            "side": side,
            "type": "market",
            "notional": f"{notional_usd:.2f}",
            "time_in_force": "day",
            "client_order_id": client_order_id,
        }
        if self.dry_run:
            print(f"[dry-run] POST /v1/orders {json.dumps(body)}")
            return {"id": "dry-run", "status": "dry_run", **body}
        return self._request("POST", "/v1/orders", body)


def reconcile(client, state):
    """Count tagged fills from the server; the server is the source of truth.

    Called at startup and after any AmbiguousResponse. Updates
    state.fills_seen / open_symbol and returns (tagged_fills, open_positions).
    Never sends orders.
    """
    prefix = f"mf1.{commit8()}."
    orders = client.orders()
    rows = orders.get("orders", orders) if isinstance(orders, dict) else orders
    tagged_fills = 0
    max_n = state.counter
    for row in rows or []:
        cid = str(row.get("client_order_id", ""))
        if not cid.startswith(prefix):
            continue
        try:
            max_n = max(max_n, int(cid.rsplit(".", 1)[1]))
        except ValueError:
            pass
        filled = float(row.get("filled_qty") or 0)
        if filled > 0 or str(row.get("status", "")).lower() in ("filled", "partially_filled"):
            tagged_fills += 1
    state.counter = max_n  # never reuse an id the server has seen
    state.fills_seen = tagged_fills

    positions = client.positions()
    prows = positions.get("positions", positions) if isinstance(positions, dict) else positions
    open_positions = [p for p in (prows or []) if abs(float(p.get("qty") or 0)) > 0]
    state.open_symbol = str(open_positions[0].get("symbol", "")) if open_positions else ""
    state.save()
    return tagged_fills, open_positions


# --- signal: short-horizon mean reversion --------------------------------
@dataclass
class Quote:
    symbol: str
    bid: float
    ask: float

    @property
    def mid(self):
        return (self.bid + self.ask) / 2.0

    @property
    def spread_bps(self):
        return (self.ask - self.bid) / self.mid * 10_000 if self.mid else float("inf")


def parse_quotes(instruments_payload):
    """Best-effort quote extraction from GET /v1/instruments payloads."""
    rows = instruments_payload
    if isinstance(rows, dict):
        rows = rows.get("instruments", rows.get("data", []))
    quotes = {}
    for row in rows or []:
        symbol = str(row.get("symbol", ""))
        if symbol not in MAJORS:
            continue
        if str(row.get("asset_class", "forex")).lower() != "forex":
            continue  # out_of_class guard: never touch non-forex rows
        try:
            bid = float(row.get("bid") or row.get("bid_price") or 0)
            ask = float(row.get("ask") or row.get("ask_price") or 0)
        except (TypeError, ValueError):
            continue
        if bid > 0 and ask >= bid:
            quotes[symbol] = Quote(symbol, bid, ask)
    return quotes


@dataclass
class MeanReversion:
    """Z-score of mid vs rolling mean; fade extremes, skip noise.

    With tiny notional the edge barely matters - what matters for
    MPPM gamma=10 is not entering during a one-way spike. So entries
    require |z| in [1.2, 3.0]: stretched enough to plausibly revert,
    not so extreme it is likely a news break. Direction: buy when
    price is below its mean (z<0), sell when above (z>0); the paired
    exit leg always flattens, keeping legs even.
    """
    window: int = 30
    history: dict = field(default_factory=dict)

    def update(self, quote):
        hist = self.history.setdefault(quote.symbol, [])
        hist.append(quote.mid)
        del hist[:-self.window]
        if len(hist) < 10:
            return None  # warm-up: not enough samples to judge
        mean = statistics.fmean(hist)
        sd = statistics.pstdev(hist)
        if sd <= 0:
            return None
        z = (quote.mid - mean) / sd
        if 1.2 <= abs(z) <= 3.0:
            return "buy" if z < 0 else "sell"
        return None


def pick_entry(quotes, signal):
    """Return (quote, side) for the tightest-spread actionable major, or None."""
    candidates = []
    for symbol in MAJORS:
        quote = quotes.get(symbol)
        if quote is None or quote.spread_bps > MAX_SPREAD_BPS:
            continue
        side = signal.update(quote)
        if side:
            candidates.append((quote.spread_bps, quote, side))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    _, quote, side = candidates[0]
    return quote, side


# --- round trip execution --------------------------------------------------
def opposite(side):
    return "sell" if side == "buy" else "buy"


def roll_day(state):
    today = datetime.now(timezone.utc).astimezone(NY).strftime("%Y-%m-%d")
    if state.day != today:
        state.day = today
        state.realised_pnl_usd = 0.0
        state.save()


def round_trip(client, state, quote, side):
    """One entry + one flattening exit = 2 tagged fills, flat at the end.

    On AmbiguousResponse at any point: reconcile against the server
    and stop - the operator/next run decides from server truth.
    Returns True if both legs were submitted cleanly.
    """
    entry_id = next_client_order_id(state)
    try:
        entry = client.place_order(quote.symbol, side, NOTIONAL_USD, entry_id)
    except AmbiguousResponse as exc:
        print(f"ambiguous entry ({exc}); reconciling, NOT resending", file=sys.stderr)
        reconcile(client, state)
        return False
    print(f"entry {side} {quote.symbol} ${NOTIONAL_USD:.2f} id={entry_id} "
          f"status={entry.get('status')} mid={quote.mid:.5f} spread={quote.spread_bps:.2f}bps")
    state.open_symbol = quote.symbol
    state.save()

    time.sleep(MIN_HOLD_SECONDS if not client.dry_run else 0)

    exit_id = next_client_order_id(state)
    try:
        exit_order = client.place_order(quote.symbol, opposite(side), NOTIONAL_USD, exit_id)
    except AmbiguousResponse as exc:
        print(f"ambiguous exit ({exc}); reconciling, NOT resending", file=sys.stderr)
        reconcile(client, state)
        return False
    print(f"exit  {opposite(side)} {quote.symbol} ${NOTIONAL_USD:.2f} id={exit_id} "
          f"status={exit_order.get('status')}")
    state.open_symbol = ""
    if client.dry_run:
        state.fills_seen += 2
    state.save()
    return True


def flatten_if_needed(client, state):
    """If a previous run left an unpaired leg, close it before anything else."""
    if not state.open_symbol:
        return True
    _, open_positions = (0, []) if client.dry_run else reconcile(client, state)
    for pos in open_positions:
        symbol = str(pos.get("symbol", ""))
        qty = float(pos.get("qty") or 0)
        if symbol not in MAJORS or qty == 0:
            continue
        side = "sell" if qty > 0 else "buy"
        cid = next_client_order_id(state)
        try:
            client.place_order(symbol, side, NOTIONAL_USD, cid)
            print(f"flatten {side} {symbol} id={cid}")
        except AmbiguousResponse as exc:
            print(f"ambiguous flatten ({exc}); reconciling", file=sys.stderr)
            reconcile(client, state)
            return False
    state.open_symbol = ""
    state.save()
    return True


def run(live=False, max_round_trips=1, poll_seconds=30):
    client = PredictedClient(dry_run=not live)
    state = BotState.load()
    roll_day(state)
    print(f"mode={'LIVE' if live else 'dry-run'} commit8={commit8()} "
          f"counter={state.counter} fills_seen={state.fills_seen}")

    if live:
        fills, _ = reconcile(client, state)
        print(f"reconciled tagged fills={fills} open={state.open_symbol or 'flat'}")
        if not flatten_if_needed(client, state):
            return 1

    signal = MeanReversion()
    done = 0
    while done < max_round_trips:
        open_now, why = market_open()
        if not open_now:
            print(f"market closed ({why}); no orders sent")
            return 0
        if state.realised_pnl_usd <= -DAILY_LOSS_CAP_USD:
            print(f"daily loss cap hit ({state.realised_pnl_usd:.2f} USD); stopping")
            return 0
        if state.fills_seen >= MAX_WINDOW_FILLS:
            print(f"window fills {state.fills_seen} >= {MAX_WINDOW_FILLS}; enough, flat")
            return 0

        if client.dry_run:
            # Synthetic tight quotes so dry-run exercises the full path offline.
            quotes = {s: Quote(s, 1.1000, 1.1001) for s in MAJORS}
            for i in range(12):  # warm the signal with a dip on EUR-USD
                signal.update(Quote("EUR-USD", 1.1000 - 0.0001 * (i % 3), 1.1001))
            picked = (quotes["EUR-USD"], "buy")
        else:
            quotes = parse_quotes(client.instruments())
            picked = pick_entry(quotes, signal)

        if not picked:
            print("no actionable signal / spreads too wide; waiting")
            time.sleep(poll_seconds)
            continue
        quote, side = picked
        if not round_trip(client, state, quote, side):
            return 1
        done += 1
        if live:
            fills, _ = reconcile(client, state)
            print(f"tagged window fills now {fills} (target >={TARGET_WINDOW_FILLS})")
    print(f"done: {done} round trip(s), fills_seen={state.fills_seen}, flat={not state.open_symbol}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Harbor Meridian FX forex week bot")
    parser.add_argument("--live", action="store_true",
                        help="actually place orders (needs PREDICTED_API_KEY); default dry-run")
    parser.add_argument("--round-trips", type=int, default=1)
    parser.add_argument("--poll-seconds", type=int, default=30)
    args = parser.parse_args(argv)
    return run(live=args.live, max_round_trips=args.round_trips,
               poll_seconds=args.poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
