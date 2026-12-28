"""Stock price tracker that sends Telegram messages.

Usage:
  python tracker.py          check prices; send any alerts or summaries due
  python tracker.py test     send current prices now, to confirm setup works

Needs two environment variables: TELEGRAM_TOKEN and TELEGRAM_CHAT_ID.
"""
import json
import os
import sys
import time
from datetime import datetime, time as clock
from pathlib import Path
from zoneinfo import ZoneInfo

from curl_cffi import requests

# ---------------------------------------------------------------- SETTINGS
ALERT_PCT = 5   # alert at a 5% move from the previous close, then 10%, 15%...

# Stock name -> Yahoo Finance ticker (Bursa stocks are the code + ".KL").
# Times are local to each exchange. Bursa prices are delayed about 15 minutes,
# so its summaries wait a little longer.
MARKETS = {
    "Bursa Malaysia": {
        "timezone": "Asia/Kuala_Lumpur", "currency": "RM",
        "open_summary": "09:20", "close": "17:00", "close_summary": "17:20",
        "stocks": {"Maybank": "1155.KL", "AXREIT": "5106.KL",
                   "CLMT": "5180.KL", "KIPREIT": "5280.KL",
                   "UOADEV": "5200.KL"},
    },
    "US market": {
        "timezone": "America/New_York", "currency": "US$",
        "open_summary": "09:35", "close": "16:00", "close_summary": "16:20",
        "stocks": {"NVDA": "NVDA", "INTC": "INTC", "Netflix": "NFLX",
                   "AMD": "AMD", "Microsoft": "MSFT", "Micron": "MU"},
    },
}

# Optional target prices, for example:
# TARGETS = {"NVDA": {"above": 160, "below": 120}}
TARGETS = {}

SILENT_SUMMARY = True      # summaries arrive without a sound; alerts do ring
WARN_AFTER_FAILURES = 4    # failed price checks in a row before warning you
# ------------------------------------------------------------------------

STATE_FILE = Path(__file__).with_name("state.json")


def fetch_quote(symbol, timezone):
    """Return price, opening price, previous close and quote time from Yahoo."""
    error = None
    for attempt in range(4):
        host = "query1" if attempt % 2 == 0 else "query2"
        try:
            response = requests.get(
                f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}",
                params={"range": "1d", "interval": "5m"},
                impersonate="chrome", timeout=20)
            response.raise_for_status()
            result = response.json()["chart"]["result"][0]
            meta = result["meta"]
            price = float(meta["regularMarketPrice"])
            previous = float(meta.get("previousClose") or meta["chartPreviousClose"])
            if price <= 0 or previous <= 0:
                raise ValueError("price or previous close is not positive")
            bars = (result.get("indicators", {}).get("quote") or [{}])[0]
            opened = next((x for x in bars.get("open") or [] if x), None)
            when = datetime.fromtimestamp(meta["regularMarketTime"],
                                          ZoneInfo(timezone))
            return {"price": price, "previous": previous, "open": opened,
                    "time": when, "pct": (price / previous - 1) * 100}
        except Exception as exc:
            error = exc
            if attempt < 3:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"no price for {symbol}: {error}")


def send(text, silent=False):
    token = os.environ["TELEGRAM_TOKEN"].strip()
    response = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": os.environ["TELEGRAM_CHAT_ID"].strip(), "text": text,
              "disable_notification": silent}, timeout=20)
    if response.status_code != 200:
        raise RuntimeError(f"Telegram refused the message: {response.text}")


def money(currency, value):
    # Bursa prices under RM1 move in half-sen steps, so show three decimals.
    decimals = 3 if currency == "RM" and value < 1 else 2
    return f"{currency}{value:.{decimals}f}"


def describe(name, currency, quote, today):
    """One stock's entry in a message, compared with the previous close."""
    if quote is None:
        return f"⚠️ {name}: price unavailable"
    if quote["time"].date() != today:
        return (f"⚪ {name}: no trades today\n"
                f"Last price: {money(currency, quote['price'])} "
                f"({quote['time']:%d %b})")
    pct = quote["pct"]
    arrow = "🟢" if pct > 0 else "🔴" if pct < 0 else "⚪"
    text = f"{arrow} {name}: {money(currency, quote['price'])} ({pct:+.2f}%)\n"
    if quote["open"]:
        text += f"Opened: {money(currency, quote['open'])}\n"
    return text + f"Previous close: {money(currency, quote['previous'])}"


def get_quotes(market):
    quotes = {}
    for name, symbol in market["stocks"].items():
        try:
            quotes[name] = fetch_quote(symbol, market["timezone"])
        except RuntimeError as exc:
            print(exc)
            quotes[name] = None
    return quotes


def check_alerts(name, currency, quote, state, today):
    """Send alerts due for one stock. State changes only after a send works."""
    if state.get("date") != today.isoformat():
        state.update(date=today.isoformat(), up=0, down=0,
                     above=False, below=False)
    entry = (describe(name, currency, quote, today)
             + f"\nPrice as of {quote['time']:%H:%M %Z}")

    # Once per level, per direction, per day.
    level = int(abs(quote["pct"]) / ALERT_PCT + 1e-9)
    side = "up" if quote["pct"] > 0 else "down"
    if level > state[side]:
        send(f"🚨 {name} is {side} {abs(quote['pct']):.1f}% "
             f"from its previous close\n\n{entry}")
        state[side] = level

    # Target prices: once per day each.
    for key, target in TARGETS.get(name, {}).items():
        hit = quote["price"] >= target if key == "above" else quote["price"] <= target
        if hit and not state[key]:
            send(f"🎯 {name} is at or {key} your target of "
                 f"{money(currency, target)}\n\n{entry}")
            state[key] = True


def check_market(title, market, state, now=None):
    now = now or datetime.now(ZoneInfo(market["timezone"]))
    today, currency = now.date(), market["currency"]
    if now.time() < clock.fromisoformat(market["open_summary"]) or now.hour >= 20:
        return  # this market's day hasn't started, or is over
    quotes = get_quotes(market)

    # Warn once if prices keep failing.
    failures = state.setdefault("failures", {})
    newly_failing = []
    for name, quote in quotes.items():
        failures[name] = 0 if quote else failures.get(name, 0) + 1
        if failures[name] == WARN_AFTER_FAILURES:
            newly_failing.append(name)
    if newly_failing:
        send(f"⚠️ No price for {', '.join(newly_failing)} in the last "
             f"{WARN_AFTER_FAILURES} checks. Alerts for them are paused until "
             "prices come back.")

    traded = [n for n, q in quotes.items() if q and q["time"].date() == today]
    if not traded:
        print(f"{title}: no trades yet today (holiday or just opened)")
        return

    if state.get("date") != today.isoformat():
        state.update(date=today.isoformat(), open_sent=False, close_sent=False)
    entries = "\n\n".join(describe(n, currency, q, today) for n, q in quotes.items())
    day = f"{now:%a %d %b}"
    if not state["open_sent"] and now.time() < clock.fromisoformat(market["close"]):
        send(f"🔔 {title} is open, {day}\nNow vs previous close\n\n{entries}",
             silent=SILENT_SUMMARY)
        state["open_sent"] = True

    alerts = state.setdefault("alerts", {})
    for name in traded:
        print(f"{name}: {quotes[name]['price']} ({quotes[name]['pct']:+.2f}%)")
        check_alerts(name, currency, quotes[name], alerts.setdefault(name, {}), today)

    if (not state["close_sent"]
            and now.time() >= clock.fromisoformat(market["close_summary"])):
        send(f"🏁 {title} has closed, {day}\nClose vs previous close\n\n{entries}",
             silent=SILENT_SUMMARY)
        state["close_sent"] = True


def main():
    for name in ("TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID"):
        if not os.environ.get(name, "").strip():
            sys.exit(f"{name} is missing. See step 3 of the README.")

    if sys.argv[1:] == ["test"]:
        parts = ["✅ Your stock tracker is connected"]
        for title, market in MARKETS.items():
            today = datetime.now(ZoneInfo(market["timezone"])).date()
            parts.append(f"— {title} —")
            parts += [describe(n, market["currency"], q, today)
                      for n, q in get_quotes(market).items()]
        send("\n\n".join(parts))
        return

    states = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    states = {title: states.get(title, {}) for title in MARKETS}
    failed = False
    for title, market in MARKETS.items():
        try:
            check_market(title, market, states[title])
        except Exception as exc:
            print(f"{title}: {exc}")
            failed = True
        STATE_FILE.write_text(json.dumps(states, indent=2) + "\n")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
