#!/usr/bin/env python3
"""Cangcimen Deep ITM Options - live bot for predicted-options-all-week-01.

Strategy (five NYSE splits: 2026-12-28/29/30/31 and 2027-01-04,
scored by annualized MPPM at gamma=10, so a steady banked day beats
a jackpot day and one big down day is the main enemy):

  * Only long US listed SPY options expiring 2027-01-15, deep in the
    money (strike roughly 9% through the spot price, delta ~0.85).
    Deep ITM keeps theta and the quoted spread small relative to
    premium, so the contract behaves like leveraged stock.
  * 09:35 ET probe: buy 1 deep-ITM call and 1 deep-ITM put. Fifteen
    minutes later the side with the better unrealized PnL on the
    venue is the morning direction; the losing probe is closed.
  * Pyramid the winning side 1 contract every ~5 minutes until net
    premium deployed reaches ~40% of split-start equity or 8
    contracts are held. Adds stop if the day is already <= -0.6%.
  * Split rails, measured against equity at the session open:
    lock +2.2% (close everything, stop for the split), trailing
    exit after a peak >= +1.5% gives back 0.6 points, hard stop
    -1.1%, and a forced flat at 15:50 ET so nothing is carried
    across splits. Positions are closed 1 contract per order.
  * Long premium only: never short, never stock/crypto/forex.

Every race order is a market order tagged mf1.<COMMIT8>.<n> with a
persistent monotonic counter. A pending order is written to the
state file before it is sent, so a crash or a 429/503 retries the
exact same client_order_id (the venue idempotency key) instead of
double-trading. The API key comes from CT_API_KEY (or the JSON key
file in PREDICTED_KEY_FILE) and is never printed or committed.

Offline checks (no orders):  python3 bot.py --selftest / --dry-run
"""

import csv
import io
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
SPLIT_DATES = {date(2026, 12, 28), date(2026, 12, 29),
               date(2026, 12, 30), date(2026, 12, 31),
               date(2027, 1, 4)}
LAST_SPLIT = date(2027, 1, 4)
SESSION_OPEN = dtime(9, 30)
PROBE_AT = dtime(9, 35)
PYRAMID_UNTIL = dtime(15, 30)
FLAT_AT = dtime(15, 50)
SESSION_CLOSE = dtime(16, 0)
TARGET_EXPIRY = "2027-01-15"
UNDERLYING = "SPY"
ITM_FRACTION = 0.09          # strike ~9% through spot
LOCK_PCT = 2.2
TRAIL_TRIGGER_PCT = 1.5
TRAIL_GIVEBACK_PP = 0.6
HARD_STOP_PCT = -1.1
PYRAMID_STOP_PCT = -0.6      # no adds once the day is this red
PREMIUM_CAP_FRACTION = 0.40  # of split-start equity, net premium
MAX_CONTRACTS = 8
PROBE_WAIT_MIN = 15
PYRAMID_EVERY_MIN = 5
USER_AGENT = "cangcimen-deep-itm-options/1.0"


def env(name, default=""):
    return os.environ.get(name, default).strip()


def load_api_key():
    key = env("CT_API_KEY") or env("PREDICTED_API_KEY")
    if key:
        return key
    path = os.path.expanduser(
        env("PREDICTED_KEY_FILE",
            "~/.private/predicted-options-week01.json"))
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict):
        for field in ("api_key", "key", "token"):
            if data.get(field):
                return str(data[field])
    return ""


class Config:
    def __init__(self):
        self.api_base = (env("CT_API_URL") or env("PREDICTED_API_URL")
                         or "https://api.predicted.gg").rstrip("/")
        self.api_key = load_api_key()
        self.commit8 = env("COMMIT8").lower()
        home_private = os.path.expanduser("~/.private")
        self.state_file = os.path.expanduser(env(
            "STATE_FILE",
            os.path.join(home_private,
                         "cangcimen-deep-itm-options-state.json")))
        self.log_file = os.path.expanduser(env(
            "LOG_FILE",
            os.path.join(home_private,
                         "cangcimen-deep-itm-options.log")))
        self.kill_file = os.path.expanduser(env(
            "KILL_FILE",
            os.path.join(home_private,
                         "cangcimen-deep-itm-options.kill")))


CFG = Config()


def log(message):
    stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S ET")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(CFG.log_file) or ".", exist_ok=True)
        with open(CFG.log_file, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- state

def load_state():
    try:
        with open(CFG.state_file, encoding="utf-8") as fh:
            state = json.load(fh)
        if isinstance(state, dict):
            state.setdefault("next_n", 1)
            state.setdefault("sessions", {})
            state.setdefault("pending", None)
            return state
    except (OSError, ValueError):
        pass
    return {"next_n": 1, "sessions": {}, "pending": None}


def save_state(state):
    directory = os.path.dirname(CFG.state_file) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = CFG.state_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1, sort_keys=True)
    os.replace(tmp, CFG.state_file)


# ------------------------------------------------------------------ API

class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {str(body)[:300]}")
        self.status = status
        self.body = body


def api_request(method, path, body=None, timeout=30):
    url = CFG.api_base + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + CFG.api_key,
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw[:500]}
        if isinstance(parsed, dict):
            parsed["_retry_after"] = exc.headers.get("Retry-After")
        raise ApiError(exc.code, parsed) from None


def first_number(mapping, fields):
    if not isinstance(mapping, dict):
        return None
    for field in fields:
        value = mapping.get(field)
        if value is None:
            continue
        try:
            return float(str(value).replace(",", ""))
        except ValueError:
            continue
    return None


def fetch_equity():
    _, data = api_request("GET", "/v1/account")
    account = data.get("account", data) if isinstance(data, dict) else {}
    equity = first_number(account, ("equity", "total_equity",
                                    "net_liquidation_value",
                                    "liquidation_value", "balance"))
    if equity is None:
        raise ApiError(0, f"no equity field in account: "
                          f"{sorted(account) if isinstance(account, dict) else type(account)}")
    return equity


def fetch_positions():
    """Return {symbol: {qty, avg_price, unrealized_pnl, market_value}}."""
    _, data = api_request("GET", "/v1/positions")
    items = []
    if isinstance(data, dict):
        for field in ("items", "positions", "data"):
            if isinstance(data.get(field), list):
                items = data[field]
                break
    elif isinstance(data, list):
        items = data
    positions = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = item.get("symbol") or item.get("instrument") or ""
        qty = first_number(item, ("qty", "quantity", "position_qty",
                                  "net_qty", "shares", "contracts"))
        if not symbol or qty is None or qty == 0:
            continue
        positions[str(symbol)] = {
            "qty": qty,
            "avg_price": first_number(
                item, ("avg_entry_price", "average_entry_price",
                       "avg_price", "average_price", "entry_price",
                       "cost_basis_per_share")),
            "unrealized_pnl": first_number(
                item, ("unrealized_pnl", "unrealized_pl", "upl",
                       "unrealised_pnl", "pnl", "profit_loss")),
            "market_value": first_number(
                item, ("market_value", "value", "current_value",
                       "position_value")),
        }
    return positions


# ------------------------------------------------------------ price feed

def _http_text(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def fetch_spot(symbol=UNDERLYING):
    """Best-effort public spot price; None when every feed fails.

    The venue serves no quotes, so strike selection reads a public
    feed. Direction never depends on this price: the probe's venue
    unrealized PnL decides that. A stale close is good enough to
    place a strike ~9% in the money.
    """
    override = env("REFERENCE_SPY_PRICE") or env("REFERENCE_PRICE")
    if override:
        try:
            return float(override)
        except ValueError:
            pass
    lower = symbol.lower()
    # Yahoo chart API first (meta price, else last non-null close):
    # Stooq answered with a browser-check page from this network.
    try:
        raw = _http_text(
            f"https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{symbol}?interval=1m&range=1d")
        result = json.loads(raw)["chart"]["result"][0]
        price = result.get("meta", {}).get("regularMarketPrice")
        if price:
            return float(price)
        closes = result["indicators"]["quote"][0]["close"]
        for close in reversed(closes):
            if close:
                return float(close)
    except Exception:
        pass
    # Stooq last-quote CSV (close column), then Stooq daily history.
    for url in (f"https://stooq.com/q/l/?s={lower}.us"
                "&f=sd2t2ohlcv&h&e=csv",
                f"https://stooq.com/q/d/l/?s={lower}.us&i=d"):
        try:
            rows = [r for r in csv.reader(io.StringIO(_http_text(url)))
                    if r and r[0].lower() not in ("symbol", "date")]
            if rows:
                close = float(rows[-1][6] if len(rows[-1]) > 6
                              else rows[-1][-2])
                if close > 0:
                    return close
        except Exception:
            continue
    return None


# -------------------------------------------------------------- contracts

def fetch_contracts():
    """SPY option contracts for the target expiry, from the venue list.

    Observed pre-market, every listed contract carries tradable=false
    while status=active, so tradable is only used as a filter when at
    least one contract in the expiry actually reports tradable=true.
    Expired listings are dropped by pinning the exact expiry (or the
    nearest later one if the target is ever missing).
    """
    items, cursor = [], None
    for _ in range(60):
        query = {"asset_class": "option", "underlying": UNDERLYING,
                 "limit": "500"}
        if cursor:
            query["cursor"] = cursor
        _, data = api_request(
            "GET", "/v1/instruments?" + urllib.parse.urlencode(query),
            timeout=60)
        batch = []
        if isinstance(data, dict):
            for field in ("items", "instruments", "data"):
                if isinstance(data.get(field), list):
                    batch = data[field]
                    break
            cursor = (data.get("next_cursor") or data.get("cursor")
                      or data.get("next"))
        items.extend(batch)
        if not cursor or not batch:
            break
    usable = []
    for item in items:
        if not isinstance(item, dict):
            continue
        expiry = str(item.get("expiration") or "")[:10]
        if expiry < TARGET_EXPIRY:
            continue
        if str(item.get("status") or "active").lower() not in (
                "active", "tradable", "listed"):
            continue
        if item.get("close_only") is True:
            continue
        strike = first_number(item, ("strike", "strike_price"))
        symbol = item.get("symbol")
        kind = str(item.get("option_type") or "").lower()
        if not symbol or strike is None or kind not in ("call", "put"):
            continue
        usable.append({"symbol": str(symbol), "expiry": expiry,
                       "strike": strike, "kind": kind,
                       "tradable": item.get("tradable") is True})
    if not usable:
        return []
    nearest = min(c["expiry"] for c in usable)
    usable = [c for c in usable if c["expiry"] == nearest]
    if any(c["tradable"] for c in usable):
        usable = [c for c in usable if c["tradable"]]
    return usable


def pick_contract(contracts, kind, spot, deeper_steps=0):
    """Deep-ITM contract: call strike ~9% below spot, put ~9% above.

    deeper_steps walks that many listed strikes further in the money
    (used once after a spread refusal).
    """
    side = sorted((c for c in contracts if c["kind"] == kind),
                  key=lambda c: c["strike"])
    if not side or not spot:
        return None
    if kind == "call":
        target = spot * (1 - ITM_FRACTION)
        at_or_below = [c for c in side if c["strike"] <= target]
        chosen = at_or_below[-1] if at_or_below else side[0]
        index = side.index(chosen) - deeper_steps
    else:
        target = spot * (1 + ITM_FRACTION)
        at_or_above = [c for c in side if c["strike"] >= target]
        chosen = at_or_above[0] if at_or_above else side[-1]
        index = side.index(chosen) + deeper_steps
    index = max(0, min(len(side) - 1, index))
    return side[index]


def intrinsic_premium(contract, spot):
    """Per-contract premium estimate in dollars (intrinsic + cushion)."""
    if not contract or not spot:
        return 0.0
    if contract["kind"] == "call":
        intrinsic = max(0.0, spot - contract["strike"])
    else:
        intrinsic = max(0.0, contract["strike"] - spot)
    return (intrinsic + 0.01 * spot) * 100.0


# ----------------------------------------------------------------- orders

def summarize_order(data):
    order = data.get("order", data) if isinstance(data, dict) else {}
    if not isinstance(order, dict):
        order = {}
    return {
        "status": str(order.get("status") or order.get("state")
                      or "unknown"),
        "filled_qty": first_number(
            order, ("filled_qty", "filled_quantity", "qty_filled",
                    "filled")),
        "avg_price": first_number(
            order, ("avg_fill_price", "average_fill_price",
                    "filled_avg_price", "avg_price", "average_price",
                    "fill_price", "price")),
    }


def is_spread_refusal(exc):
    text = json.dumps(exc.body).lower() if exc.body else ""
    return "spread" in text


def place_order(state, symbol, side, qty=1):
    """Send one tagged market order; retry idempotently.

    The pending order (with its counter) is persisted before sending,
    so any retry - after 429/503, a network error, or a process
    restart - reuses the same client_order_id and body.
    Returns (summary, error) where exactly one is meaningful: a
    summary dict on a definitive venue answer, else the ApiError.
    """
    pending = state.get("pending")
    if pending and not (pending.get("symbol") == symbol
                        and pending.get("side") == side
                        and int(pending.get("qty", 1)) == qty):
        # Never abandon an unresolved order for a new intent: its
        # idempotency key is the only proof it did not double-fill.
        resolve_pending(state)
        pending = state.get("pending")
        if pending:
            log("previous order still unresolved; "
                "not placing a different order")
            return None, ApiError(0, "pending order unresolved")
    if pending and pending.get("symbol") == symbol \
            and pending.get("side") == side \
            and int(pending.get("qty", 1)) == qty:
        body = pending["body"]
    else:
        n = int(state.get("next_n", 1))
        body = {
            "client_order_id": f"mf1.{CFG.commit8}.{n}",
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "qty": str(qty),
            "time_in_force": "day",
        }
        state["next_n"] = n + 1
        state["pending"] = {"symbol": symbol, "side": side,
                            "qty": qty, "body": body}
        save_state(state)
    delay = 2.0
    for attempt in range(8):
        try:
            _, data = api_request("POST", "/v1/orders", body)
            summary = summarize_order(data)
            state["pending"] = None
            save_state(state)
            log(f"order {body['client_order_id']} {side} {qty} "
                f"{symbol} -> {summary['status']} "
                f"filled={summary['filled_qty']} "
                f"avg={summary['avg_price']}")
            return summary, None
        except ApiError as exc:
            if exc.status in (429, 503) or exc.status == 0:
                wait = delay
                retry_after = (exc.body.get("_retry_after")
                               if isinstance(exc.body, dict) else None)
                try:
                    wait = max(wait, float(retry_after))
                except (TypeError, ValueError):
                    pass
                log(f"order {body['client_order_id']} HTTP "
                    f"{exc.status}; retry same id in {wait:.0f}s "
                    f"(attempt {attempt + 1})")
                time.sleep(min(wait, 120))
                delay = min(delay * 2, 60)
                continue
            state["pending"] = None
            save_state(state)
            log(f"order {body['client_order_id']} {side} {qty} "
                f"{symbol} refused HTTP {exc.status}: "
                f"{str(exc.body)[:240]}")
            return None, exc
        except Exception as exc:  # network error: outcome unknown
            log(f"order {body['client_order_id']} network error "
                f"{exc!r}; retry same id in {delay:.0f}s")
            time.sleep(min(delay, 60))
            delay = min(delay * 2, 60)
    log(f"order {body['client_order_id']} still unresolved; "
        "pending kept for idempotent retry")
    return None, ApiError(0, "unresolved after retries")


def resolve_pending(state):
    pending = state.get("pending")
    if pending:
        log(f"resolving pending order {pending['body']['client_order_id']}"
            f" {pending['side']} {pending['symbol']}")
        place_order(state, pending["symbol"], pending["side"],
                    int(pending.get("qty", 1)))


def close_all(state, reason):
    """Sell every long contract, 1 per order; never sell unheld qty."""
    log(f"closing all positions: {reason}")
    for _ in range(40):
        try:
            positions = fetch_positions()
        except Exception as exc:
            log(f"positions fetch failed while closing: {exc!r}")
            time.sleep(15)
            continue
        longs = {s: p for s, p in positions.items() if p["qty"] > 0}
        if not longs:
            log("flat confirmed")
            return True
        for symbol in sorted(longs):
            summary, error = place_order(state, symbol, "sell", 1)
            if error is not None and not is_spread_refusal(error):
                time.sleep(10)
            elif error is not None:
                log(f"sell {symbol} refused on spread; "
                    "will retry on next close pass")
                time.sleep(20)
    log("close_all did not reach flat after 40 passes")
    return False


# ------------------------------------------------------------- session(s)

def rail_exit(pct, peak_pct):
    """Return the exit reason when a split rail fires, else None."""
    if pct >= LOCK_PCT:
        return f"profit lock {pct:+.2f}% >= +{LOCK_PCT}%"
    if peak_pct >= TRAIL_TRIGGER_PCT \
            and peak_pct - pct >= TRAIL_GIVEBACK_PP:
        return (f"trailing exit peak {peak_pct:+.2f}% "
                f"now {pct:+.2f}%")
    if pct <= HARD_STOP_PCT:
        return f"hard stop {pct:+.2f}% <= {HARD_STOP_PCT}%"
    return None


def premium_of(summary, contract, spot):
    if summary and summary.get("avg_price"):
        return summary["avg_price"] * 100.0
    return intrinsic_premium(contract, spot)


def buy_with_spread_retry(state, session, contracts, kind, spot):
    """Buy 1 contract of `kind`; on a spread refusal retry once with
    the next listed strike deeper in the money. Returns the contract
    actually bought, or None."""
    for deeper in (0, 1):
        contract = pick_contract(contracts, kind, spot, deeper)
        if contract is None:
            log(f"no {kind} contract available near spot {spot}")
            return None
        summary, error = place_order(state, contract["symbol"],
                                     "buy", 1)
        if summary is not None:
            session["premium_net"] = session.get("premium_net", 0.0) \
                + premium_of(summary, contract, spot)
            session["last_premium"] = premium_of(summary, contract,
                                                 spot)
            return contract
        if error is not None and is_spread_refusal(error) \
                and deeper == 0:
            log(f"{contract['symbol']} refused on spread; "
                "trying one strike deeper ITM once")
            continue
        return None
    return None


def run_session(state, today):
    """Trade one split date until flat/done; returns when finished."""
    key = today.isoformat()
    session = state["sessions"].setdefault(key, {
        "phase": "idle", "peak_pct": 0.0, "premium_net": 0.0,
        "done": False,
    })
    if session.get("done"):
        return
    resolve_pending(state)
    # Start clean: anything held at the open is yesterday's leftover.
    try:
        positions = fetch_positions()
    except Exception as exc:
        log(f"positions fetch failed at session start: {exc!r}")
        return
    if any(p["qty"] > 0 for p in positions.values()) \
            and session["phase"] == "idle":
        close_all(state, "leftover position at session open")
    if not session.get("start_equity"):
        session["start_equity"] = fetch_equity()
        save_state(state)
        log(f"{key} split start equity "
            f"${session['start_equity']:,.2f}")
    start_equity = float(session["start_equity"])
    contracts = session.get("_contracts")
    spot = session.get("spot") or fetch_spot() \
        or state.get("last_spot")
    if spot:
        state["last_spot"] = spot
        session["spot"] = spot
        save_state(state)
    log(f"{key} spot={spot} phase={session['phase']}")

    while True:
        now = datetime.now(ET)
        if now.date() != today or now.time() >= SESSION_CLOSE:
            if not session.get("done"):
                close_all(state, "session close reached")
                session["done"] = True
                session["phase"] = "done"
                save_state(state)
            return
        if os.path.exists(CFG.kill_file):
            close_all(state, "kill switch")
            session["done"] = True
            save_state(state)
            raise SystemExit("kill switch: flat and stopped")
        try:
            equity = fetch_equity()
        except Exception as exc:
            log(f"equity fetch failed: {exc!r}")
            time.sleep(30)
            continue
        pct = (equity - start_equity) / start_equity * 100.0
        session["peak_pct"] = max(float(session.get("peak_pct", 0.0)),
                                  pct)
        session["last_equity"] = equity
        session["last_pct"] = pct
        save_state(state)
        log(f"{key} equity ${equity:,.2f} day {pct:+.2f}% "
            f"peak {session['peak_pct']:+.2f}% "
            f"phase {session['phase']} "
            f"premium_net ${session.get('premium_net', 0):,.0f}")

        reason = rail_exit(pct, session["peak_pct"])
        if now.time() >= FLAT_AT:
            reason = reason or "forced flat 15:50 ET"
        if reason and session["phase"] != "idle":
            close_all(state, reason)
            session["done"] = True
            session["phase"] = "done"
            session["exit_reason"] = reason
            save_state(state)
            return
        if reason and session["phase"] == "idle" \
                and now.time() >= FLAT_AT:
            session["done"] = True
            session["phase"] = "done"
            session["exit_reason"] = reason
            save_state(state)
            return

        phase = session["phase"]
        if phase == "idle" and now.time() >= PROBE_AT:
            if contracts is None:
                contracts = fetch_contracts()
                log(f"contracts for expiry: {len(contracts)}")
            if not spot:
                spot = fetch_spot() or state.get("last_spot")
            if not contracts or not spot:
                log("probe waiting: contracts or spot unavailable")
                if now.time() >= dtime(14, 0):
                    session["done"] = True
                    session["exit_reason"] = "no contracts/spot"
                    save_state(state)
                    return
                time.sleep(60)
                continue
            call = buy_with_spread_retry(state, session, contracts,
                                         "call", spot)
            put = buy_with_spread_retry(state, session, contracts,
                                        "put", spot)
            session["call_symbol"] = call["symbol"] if call else None
            session["put_symbol"] = put["symbol"] if put else None
            session["probe_at"] = now.isoformat()
            session["phase"] = "probe"
            save_state(state)
            if not call and not put:
                log("both probes refused; retrying in 10 minutes")
                session["phase"] = "idle"
                session["probe_at"] = None
                save_state(state)
                time.sleep(600)
            continue

        if phase == "probe":
            probe_at = datetime.fromisoformat(session["probe_at"])
            if now - probe_at < timedelta(minutes=PROBE_WAIT_MIN):
                time.sleep(30)
                continue
            positions = fetch_positions()

            def side_pnl(symbol):
                pos = positions.get(symbol or "")
                if not pos:
                    return None
                if pos["unrealized_pnl"] is not None:
                    return pos["unrealized_pnl"]
                if pos["market_value"] is not None \
                        and pos["avg_price"] is not None:
                    return pos["market_value"] \
                        - pos["avg_price"] * 100.0 * pos["qty"]
                return 0.0

            call_pnl = side_pnl(session.get("call_symbol"))
            put_pnl = side_pnl(session.get("put_symbol"))
            log(f"probe PnL call={call_pnl} put={put_pnl}")
            if call_pnl is None and put_pnl is None:
                log("no probe position filled; back to idle")
                session["phase"] = "idle"
                save_state(state)
                time.sleep(300)
                continue
            if put_pnl is not None and (call_pnl is None
                                        or put_pnl > call_pnl):
                direction, winner, loser = (
                    "put", session["put_symbol"],
                    session.get("call_symbol"))
            else:
                direction, winner, loser = (
                    "call", session["call_symbol"],
                    session.get("put_symbol"))
            session["direction"] = direction
            session["winner_symbol"] = winner
            if loser and positions.get(loser, {}).get("qty", 0) > 0:
                summary, _ = place_order(state, loser, "sell", 1)
                if summary is not None:
                    session["premium_net"] -= premium_of(
                        summary, None, spot) if summary.get(
                            "avg_price") else 0.0
            session["phase"] = "pyramid"
            session["last_add_at"] = now.isoformat()
            save_state(state)
            log(f"direction={direction} winner={winner}")
            continue

        if phase == "pyramid":
            last_add = datetime.fromisoformat(
                session.get("last_add_at") or now.isoformat())
            positions = fetch_positions()
            held = sum(p["qty"] for p in positions.values()
                       if p["qty"] > 0)
            cap = PREMIUM_CAP_FRACTION * start_equity
            est_next = session.get("last_premium") or (
                intrinsic_premium(
                    pick_contract(contracts or [], session["direction"],
                                  spot) if contracts else None, spot))
            if now.time() < PYRAMID_UNTIL \
                    and now - last_add >= timedelta(
                        minutes=PYRAMID_EVERY_MIN) \
                    and held < MAX_CONTRACTS \
                    and session.get("premium_net", 0.0) + est_next \
                    <= cap * 1.1 \
                    and pct > PYRAMID_STOP_PCT:
                if contracts is None:
                    contracts = fetch_contracts()
                contract = next(
                    (c for c in contracts or []
                     if c["symbol"] == session["winner_symbol"]), None)
                summary, error = place_order(
                    state, session["winner_symbol"], "buy", 1)
                if summary is not None:
                    paid = premium_of(summary, contract, spot)
                    session["premium_net"] = session.get(
                        "premium_net", 0.0) + paid
                    session["last_premium"] = paid
                elif error is not None and is_spread_refusal(error):
                    log("pyramid add refused on spread; "
                        "not spamming, rails still guard the book")
                    session["phase"] = "hold"
                session["last_add_at"] = now.isoformat()
                save_state(state)
                continue
            time.sleep(30)
            continue

        time.sleep(30)  # hold / waiting for probe time


def main(argv):
    if "--selftest" in argv:
        return selftest()
    if "--dry-run" in argv:
        print("dry-run: no network, no orders")
        print(f"splits={sorted(d.isoformat() for d in SPLIT_DATES)} "
              f"probe={PROBE_AT} flat={FLAT_AT} expiry={TARGET_EXPIRY}")
        print(f"lock=+{LOCK_PCT}% trail>={TRAIL_TRIGGER_PCT}%/"
              f"-{TRAIL_GIVEBACK_PP}pp stop={HARD_STOP_PCT}% "
              f"premium_cap={PREMIUM_CAP_FRACTION:.0%} "
              f"max_contracts={MAX_CONTRACTS}")
        print(f"commit8={'set' if CFG.commit8 else 'MISSING'} "
              f"api_key={'set' if CFG.api_key else 'MISSING'}")
        return 0
    if len(CFG.commit8) != 8 or any(
            c not in "0123456789abcdef" for c in CFG.commit8):
        print("COMMIT8 must be the first 8 hex chars of the "
              "submitted commit", file=sys.stderr)
        return 2
    if not CFG.api_key:
        print("no API key: set CT_API_KEY or PREDICTED_KEY_FILE",
              file=sys.stderr)
        return 2
    state = load_state()
    log(f"bot start commit8={CFG.commit8} next_n={state['next_n']}")
    while True:
        now = datetime.now(ET)
        today = now.date()
        if os.path.exists(CFG.kill_file):
            if today in SPLIT_DATES and SESSION_OPEN <= now.time() \
                    < SESSION_CLOSE:
                close_all(state, "kill switch")
            log("kill switch present; stopped")
            return 0
        if today > LAST_SPLIT:
            log("race window over; stopped")
            return 0
        if today in SPLIT_DATES and SESSION_OPEN <= now.time() \
                < SESSION_CLOSE:
            run_session(state, today)
            state = load_state()
            continue
        # Outside a session: wait. After the last split's flat time
        # there is nothing left to do.
        if today == LAST_SPLIT and now.time() >= FLAT_AT:
            log("last split flat; stopped")
            return 0
        time.sleep(60)


def selftest():
    assert rail_exit(2.2, 2.2)
    assert rail_exit(0.9, 1.5)
    assert rail_exit(-1.1, 0.0)
    assert rail_exit(1.0, 1.4) is None
    assert rail_exit(-0.5, 0.4) is None
    contracts = [
        {"symbol": f"SPY270115C{int(k * 1000):08d}", "expiry": TARGET_EXPIRY,
         "strike": float(k), "kind": "call", "tradable": False}
        for k in range(600, 801, 5)] + [
        {"symbol": f"SPY270115P{int(k * 1000):08d}", "expiry": TARGET_EXPIRY,
         "strike": float(k), "kind": "put", "tradable": False}
        for k in range(600, 901, 5)]
    call = pick_contract(contracts, "call", 740.0)
    put = pick_contract(contracts, "put", 740.0)
    assert call["strike"] == 670.0, call
    assert put["strike"] == 810.0, put
    deeper = pick_contract(contracts, "call", 740.0, deeper_steps=1)
    assert deeper["strike"] == 665.0, deeper
    assert intrinsic_premium(call, 740.0) == (70.0 + 7.4) * 100.0
    summary = summarize_order({"order": {"status": "filled",
                                         "filled_qty": "1",
                                         "avg_fill_price": "71.20"}})
    assert summary["filled_qty"] == 1.0
    assert summary["avg_price"] == 71.20
    print("selftest OK: rails, strike picking, premium, order parsing")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
