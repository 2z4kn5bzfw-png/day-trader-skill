#!/usr/bin/env python3
"""Trade journal for trader-journal: paper trades you would have taken, tracked
against real prices. Standard library only. It never places an order.

    python3 journal.py add --symbol SAP.DE --entry 230 --target 250 --stop 220
    python3 journal.py add --symbol AAPL --entry 352.27 --target 380 --stop 338 --hold-days 10 --qty 5
    python3 journal.py close --symbol SAP.DE --price 245            # sold today at 245
    python3 journal.py close --id 3 --price 245 --date 2026-12-14
    python3 journal.py status                                       # every entry, prices now, the balance
    python3 journal.py status --json
    python3 journal.py remove --id 3                                # a typo, not a loss: delete the entry

The journal lives in trader/journal.json (--journal PATH to move it). Each
entry: id, symbol, exchange, currency, date (the entry day on the stock's own
exchange), entry, stop, target, optional hold_days, qty and note, and once
closed: close_date, close_price and how ("manual", "target", "stop", "time").

How status works, per entry (daily bars from Yahoo, one request per ticker):
  - The days AFTER the entry day are checked in order. The entry day itself is
    not: a daily bar does not say whether its low came before or after your
    buy. A gap through the stop or the target fills at that day's open; a day
    that touches both counts as the stop (the conservative call).
  - hold_days: still open after that many trading days on its exchange =
    closed at that day's close ("time").
  - A manual close (close) ends the trade on its date at your price, unless
    the stop or the target was hit on an earlier day: then that hit counts,
    and status says your close came after it.
  - Open entries show the latest price, the profit or loss so far, and how far
    the stop and the target are.
  - The balance: closed and open trades, wins and losses, hit rate, average
    and summed percent, summed R (profit in units of the risk), and money per
    currency for entries with a qty.

Not financial advice: a journal of trades you did not take leaves out
slippage, fees and the nerves of a real position.
"""

import argparse
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import markets  # noqa: E402  exchanges, clocks and calendars (a copy is in each skill that needs one)

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
HOSTS = ("query2", "query1")
PAUSE = 0.4
BACKOFF = 3.0
DEFAULT_PATH = "trader/journal.json"
NOTE = "A journal of trades you did not take leaves out slippage, fees and nerves. Not financial advice."


class JournalError(Exception):
    pass


# ---------------------------------------------------------------- the file

def load(path):
    if not os.path.exists(path):
        return {"created_by": "trader-journal", "entries": []}
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except ValueError as e:
        raise JournalError("%s is not valid JSON: %s" % (path, e))
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), list):
        raise JournalError("%s is not a trade journal (no \"entries\" list)" % path)
    return doc


def save(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def _num(v, what):
    try:
        x = float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        raise JournalError("%s wants a number, not %r" % (what, v))
    if not x > 0:
        raise JournalError("%s must be above 0, got %r" % (what, v))
    return x


def _date(text, what="--date"):
    try:
        return datetime.date.fromisoformat(str(text))
    except ValueError:
        raise JournalError("%s wants YYYY-MM-DD, not %r" % (what, text))


def add_entry(doc, symbol, entry, stop, target, day, hold_days=None, qty=None, note=None):
    """Pure: a new open entry (long only), appended to doc. Returns it."""
    sym = str(symbol or "").strip().upper()
    if not re.match(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$", sym):
        raise JournalError("--symbol wants a ticker like AAPL, SAP.DE or 7203.T, not %r" % symbol)
    ex = markets.exchange_of(sym)
    if ex is None:
        raise JournalError("%s: that exchange suffix is not supported (NYSE/Nasdaq, .DE, .PA, .AS, .L, .T)" % sym)
    entry, stop, target = _num(entry, "--entry"), _num(stop, "--stop"), _num(target, "--target")
    if not stop < entry < target:
        raise JournalError("a long needs stop < entry < target (got stop %g, entry %g, target %g)"
                           % (stop, entry, target))
    if hold_days is not None and not 1 <= int(hold_days) <= 250:
        raise JournalError("--hold-days wants 1 to 250 trading days")
    if qty is not None and not float(qty) > 0:
        raise JournalError("--qty must be above 0")
    nid = max([int(e.get("id", 0)) for e in doc["entries"]] + [0]) + 1
    e = {"id": nid, "symbol": sym, "exchange": ex, "currency": markets.EXCHANGES[ex]["currency"],
         "side": "buy", "date": day.isoformat(), "entry": entry, "stop": stop, "target": target,
         "risk_per_share": round(entry - stop, 6), "reward_risk": round((target - entry) / (entry - stop), 2)}
    if hold_days is not None:
        e["hold_days"] = int(hold_days)
        e["exit_by"] = markets.add_trading_days(ex, day, int(hold_days)).isoformat()
    if qty is not None:
        e["qty"] = float(qty) if float(qty) != int(float(qty)) else int(float(qty))
    if note:
        e["note"] = str(note)
    doc["entries"].append(e)
    return e


def find_open(doc, symbol=None, eid=None):
    if eid is not None:
        for e in doc["entries"]:
            if int(e["id"]) == int(eid):
                return e
        raise JournalError("no entry with id %s" % eid)
    sym = str(symbol or "").upper()
    hits = [e for e in doc["entries"] if e["symbol"] == sym and not e.get("close_date")]
    if not hits:
        raise JournalError("no open entry for %s (status shows them all)" % sym)
    if len(hits) > 1:
        raise JournalError("%d open entries for %s: say which with --id (%s)"
                           % (len(hits), sym, ", ".join(str(e["id"]) for e in hits)))
    return hits[0]


def close_entry(e, price, day):
    """Pure: a manual close at your price on that day."""
    if e.get("close_date"):
        raise JournalError("entry %s (%s) is already closed on %s" % (e["id"], e["symbol"], e["close_date"]))
    if day.isoformat() < e["date"]:
        raise JournalError("the close %s is before the entry %s" % (day.isoformat(), e["date"]))
    e["close_date"] = day.isoformat()
    e["close_price"] = _num(price, "--price")
    e["how"] = "manual"
    return e


# ---------------------------------------------------------------- prices

def chart_url(sym, host, rng):
    return "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=%s&interval=1d" % (
        host, urllib.parse.quote(markets.yahoo_symbol(sym)), rng)


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_chart(sym, rng):
    last = None
    for host in HOSTS:
        for attempt in (0, 1):
            try:
                return _get(chart_url(sym, host, rng))
            except urllib.error.HTTPError as e:
                last = e.code
                if e.code == 404:
                    raise JournalError("Yahoo has no chart for %s (check the ticker)" % sym)
                if e.code == 429 and attempt == 0:
                    time.sleep(BACKOFF)
                    continue
                break
            except (urllib.error.URLError, OSError) as e:
                raise JournalError("could not reach Yahoo: %s" % getattr(e, "reason", e))
    raise JournalError("Yahoo answered HTTP %s for %s" % (last, sym))


def range_for(start, today):
    days = (today - start).days
    for rng, n in (("1mo", 25), ("3mo", 85), ("6mo", 175), ("1y", 360), ("2y", 725), ("5y", 1820)):
        if days <= n:
            return rng
    return "10y"


def parse_chart(text, sym, ex):
    """-> {"bars": [{date, o, h, l, c}], "price", "price_time", "currency"} on the exchange's own dates."""
    try:
        res = json.loads(text)["chart"]["result"][0]
    except (ValueError, KeyError, TypeError, IndexError):
        raise JournalError("Yahoo returned no chart for %s" % sym)
    meta = res.get("meta") or {}
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    out = {}
    for i, ts in enumerate(res.get("timestamp") or []):
        row = [(q.get(k) or [None] * (i + 1))[i] if i < len(q.get(k) or []) else None for k in ("open", "high", "low", "close")]
        if ts is None or None in row:
            continue
        d = markets.to_local(ex, markets.utc_of(ts)).date().isoformat()
        o, h, l, c = row
        out[d] = {"date": d, "o": o, "h": max(h, o, c), "l": min(l, o, c), "c": c}
    pt = meta.get("regularMarketTime")
    return {"bars": [out[d] for d in sorted(out)], "price": meta.get("regularMarketPrice"),
            "price_time": markets.to_local(ex, markets.utc_of(pt)).strftime("%Y-%m-%d %H:%M") if pt else None,
            "currency": meta.get("currency")}


# ---------------------------------------------------------------- evaluation

def evaluate(e, chart, now_utc):
    """Pure: an entry + its chart -> the entry's state today. Long only."""
    entry, stop, target = e["entry"], e["stop"], e["target"]
    risk = entry - stop
    ex = e["exchange"]
    today = markets.market_status(ex, now_utc)
    st = {"id": e["id"], "symbol": e["symbol"], "currency": e.get("currency"), "date": e["date"],
          "entry": entry, "stop": stop, "target": target, "qty": e.get("qty")}
    close_day = e.get("close_date")
    exit_by = e.get("exit_by")
    finished_today = today["reason"] in ("after the close", "weekend") or "holiday" in today["reason"]
    hit = None
    for b in chart["bars"]:
        if b["date"] <= e["date"]:
            continue
        if close_day and b["date"] > close_day:
            break
        # today's bar may still be moving: a touch of the stop or target counts, its close does not yet
        if b["o"] <= stop:
            hit = ("stop", b["date"], b["o"], "gap through the stop at the open")
        elif b["o"] >= target:
            hit = ("target", b["date"], b["o"], "gap over the target at the open")
        elif b["l"] <= stop:
            hit = ("stop", b["date"], stop, "")
        elif b["h"] >= target:
            hit = ("target", b["date"], target, "")
        if hit:
            if close_day and hit[1] == close_day:
                hit = None  # the same day as your own close: your close stands (the order inside the day is unknown)
            break
        if exit_by and b["date"] >= exit_by and (b["date"] < today["date"] or finished_today):
            hit = ("time", b["date"], b["c"], "held %s trading days" % e.get("hold_days"))
            break
    notes = []
    if hit and close_day and hit[1] < close_day:
        notes.append("your close on %s at %s came after the %s on %s" % (
            close_day, markets.money(e["close_price"], e.get("currency")), hit[0], hit[1]))
    if hit:
        st.update({"status": "closed", "how": hit[0], "exit_date": hit[1], "exit_price": hit[2]})
        if hit[3]:
            notes.append(hit[3])
    elif close_day:
        st.update({"status": "closed", "how": "manual", "exit_date": close_day, "exit_price": e["close_price"]})
    else:
        price = chart.get("price") or (chart["bars"][-1]["c"] if chart["bars"] else None)
        if price is None:
            raise JournalError("no price for %s" % e["symbol"])
        st.update({"status": "open", "how": None, "exit_date": None, "exit_price": price,
                   "price_time": chart.get("price_time"),
                   "to_stop_pct": round(100.0 * (stop / price - 1), 2),
                   "to_target_pct": round(100.0 * (target / price - 1), 2)})
        if exit_by:
            st["exit_by"] = exit_by
            st["days_left"] = markets.trading_days_between(ex, datetime.date.fromisoformat(today["date"]),
                                                           datetime.date.fromisoformat(exit_by))
    px = st["exit_price"]
    st["pnl_per_share"] = round(px - entry, 6)
    st["pnl_pct"] = round(100.0 * (px / entry - 1), 2)
    st["R"] = round((px - entry) / risk, 2)
    if e.get("qty"):
        st["pnl"] = round((px - entry) * float(e["qty"]), 2)
    st["notes"] = notes
    return st


def balance(states):
    closed = [s for s in states if s["status"] == "closed"]
    opened = [s for s in states if s["status"] == "open"]
    wins = [s for s in closed if s["pnl_per_share"] > 0]
    losses = [s for s in closed if s["pnl_per_share"] < 0]
    money = {}
    for s in states:
        if s.get("pnl") is not None:
            k = (s["currency"], s["status"])
            money[k] = round(money.get(k, 0.0) + s["pnl"], 2)
    out = {"entries": len(states), "closed": len(closed), "open": len(opened), "wins": len(wins),
           "losses": len(losses), "hit_rate": round(len(wins) / len(closed), 4) if closed else None,
           "closed_R": round(sum(s["R"] for s in closed), 2), "open_R": round(sum(s["R"] for s in opened), 2),
           "closed_avg_pct": round(sum(s["pnl_pct"] for s in closed) / len(closed), 2) if closed else None,
           "open_avg_pct": round(sum(s["pnl_pct"] for s in opened) / len(opened), 2) if opened else None,
           "money": [{"currency": c, "status": st, "pnl": v} for (c, st), v in sorted(money.items())]}
    return out


# ---------------------------------------------------------------- output

def _m(x, cur):
    return markets.money(x, cur or "USD")


def report(states, bal, now_utc):
    lines = ["Trade journal, %s (prices from Yahoo, delayed)." % markets.to_local("NYSE", now_utc).strftime(
        "%Y-%m-%d %H:%M New York")]
    if not states:
        lines.append("No entries yet: journal.py add --symbol SAP.DE --entry 230 --target 250 --stop 220")
        return lines
    for s in states:
        cur = s["currency"]
        head = "#%d %s  bought %s on %s, stop %s, target %s" % (
            s["id"], s["symbol"], _m(s["entry"], cur), s["date"], _m(s["stop"], cur), _m(s["target"], cur))
        if s.get("qty"):
            head += ", %s shares" % s["qty"]
        lines.append(head)
        if s["status"] == "open":
            line = "    OPEN   now %s (%s): %+.2f %% (%+.2fR)%s. Stop %+.1f %% away, target %+.1f %% away" % (
                _m(s["exit_price"], cur), s.get("price_time") or "latest", s["pnl_pct"], s["R"],
                (", %s" % _m(s["pnl"], cur)) if s.get("pnl") is not None else "", s["to_stop_pct"], s["to_target_pct"])
            if s.get("exit_by"):
                line += ", %d trading day(s) left (out by %s)" % (s["days_left"], s["exit_by"])
            lines.append(line + ".")
        else:
            word = {"target": "TARGET hit", "stop": "STOP hit", "time": "TIME up", "manual": "CLOSED by you"}[s["how"]]
            lines.append("    %s on %s at %s: %+.2f %% (%+.2fR)%s." % (
                word, s["exit_date"], _m(s["exit_price"], cur), s["pnl_pct"], s["R"],
                (", %s" % _m(s["pnl"], cur)) if s.get("pnl") is not None else ""))
        for n in s.get("notes") or []:
            lines.append("    note: " + n)
    b = bal
    lines.append("")
    lines.append("Balance: %d entries, %d closed (%d won, %d lost%s), %d open." % (
        b["entries"], b["closed"], b["wins"], b["losses"],
        (", hit rate %.0f %%" % (100 * b["hit_rate"])) if b["hit_rate"] is not None else "", b["open"]))
    if b["closed"]:
        lines.append("  Closed: %+.2fR in total, %+.2f %% per trade on average." % (b["closed_R"], b["closed_avg_pct"]))
    if b["open"]:
        lines.append("  Open:   %+.2fR in total so far, %+.2f %% per trade on average." % (b["open_R"], b["open_avg_pct"]))
    for m in b["money"]:
        lines.append("  %s %s: %s" % (m["status"].capitalize(), m["currency"], _m(m["pnl"], m["currency"])))
    lines.append("The entry day is not checked for a stop or target touch (a daily bar cannot say what came first).")
    lines.append(NOTE)
    return lines


# ---------------------------------------------------------------- commands

def parse_now(text):
    if not text:
        return markets.now_utc()
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise JournalError("--now wants a time like \"2026-12-10 10:15\" (New York) or ...Z")
    if dt.tzinfo is None:
        return markets.local_to_utc("NYSE", dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def _today(sym, now):
    ex = markets.exchange_of(sym) or "NYSE"
    return datetime.date.fromisoformat(markets.market_status(ex, now)["date"])


def cmd_add(a):
    now = parse_now(a.now)
    doc = load(a.journal)
    day = _date(a.date) if a.date else _today(a.symbol, now)
    e = add_entry(doc, a.symbol, a.entry, a.stop, a.target, day, a.hold_days, a.qty, a.note)
    save(a.journal, doc)
    cur = e["currency"]
    print("Added #%d: %s bought %s on %s, stop %s, target %s (risk %s a share, reward:risk %s)%s." % (
        e["id"], e["symbol"], _m(e["entry"], cur), e["date"], _m(e["stop"], cur), _m(e["target"], cur),
        _m(e["risk_per_share"], cur), e["reward_risk"],
        (", hold up to %d trading days (out by %s)" % (e["hold_days"], e["exit_by"])) if e.get("hold_days") else ""))
    print("Saved in %s. journal.py status shows where it stands. Nothing was placed." % a.journal)
    return 0


def cmd_close(a):
    now = parse_now(a.now)
    doc = load(a.journal)
    e = find_open(doc, a.symbol, a.id)
    day = _date(a.date) if a.date else _today(e["symbol"], now)
    close_entry(e, a.price, day)
    save(a.journal, doc)
    pct = 100.0 * (e["close_price"] / e["entry"] - 1)
    print("Closed #%d %s at %s on %s: %+.2f %% (%+.2fR). journal.py status checks whether the stop or the "
          "target came first." % (e["id"], e["symbol"], _m(e["close_price"], e["currency"]), e["close_date"], pct,
                                  (e["close_price"] - e["entry"]) / (e["entry"] - e["stop"])))
    return 0


def cmd_remove(a):
    doc = load(a.journal)
    e = find_open(doc, eid=a.id)
    doc["entries"] = [x for x in doc["entries"] if x is not e]
    save(a.journal, doc)
    print("Removed #%d (%s %s)." % (e["id"], e["symbol"], e["date"]))
    return 0


def collect(doc, now, offline=None, pause=PAUSE):
    charts, errors = {}, []
    syms = sorted({e["symbol"] for e in doc["entries"]})
    for i, sym in enumerate(syms):
        ex = markets.exchange_of(sym)
        first = min(datetime.date.fromisoformat(e["date"]) for e in doc["entries"] if e["symbol"] == sym)
        try:
            if offline:
                path = os.path.join(offline, "%s-1d.json" % sym)
                if not os.path.exists(path):
                    raise JournalError("no offline chart %s" % path)
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            else:
                if i and pause:
                    time.sleep(pause)
                text = fetch_chart(sym, range_for(first, markets.to_local(ex, now).date()))
            charts[sym] = parse_chart(text, sym, ex)
        except JournalError as e:
            errors.append(str(e))
    return charts, errors


def cmd_status(a):
    now = parse_now(a.now)
    doc = load(a.journal)
    charts, errors = collect(doc, now, a.offline)
    states = []
    for e in doc["entries"]:
        if e["symbol"] in charts:
            states.append(evaluate(e, charts[e["symbol"]], now))
    bal = balance(states)
    if a.json:
        print(json.dumps({"entries": states, "balance": bal, "errors": errors}, indent=2))
    else:
        print("\n".join(report(states, bal, now)))
        for er in errors:
            print("error: " + er)
    return 0 if states or not doc["entries"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Trade journal (trader-journal): paper trades against real prices.")
    ap.add_argument("--journal", default=DEFAULT_PATH, help="the journal file (default trader/journal.json)")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("add", help="log a trade you would have taken")
    p.add_argument("--symbol", required=True)
    p.add_argument("--entry", required=True, help="the price you would have bought at")
    p.add_argument("--stop", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--hold-days", type=int, help="optional: hold at most N trading days")
    p.add_argument("--qty", type=float, help="optional: shares, for a money balance")
    p.add_argument("--date", help="the entry day YYYY-MM-DD (default today on the stock's exchange)")
    p.add_argument("--note")
    p.add_argument("--now")
    p = sub.add_parser("close", help="close an open trade at your price")
    p.add_argument("--symbol")
    p.add_argument("--id", type=int)
    p.add_argument("--price", required=True)
    p.add_argument("--date", help="the close day YYYY-MM-DD (default today on the stock's exchange)")
    p.add_argument("--now")
    p = sub.add_parser("status", help="every entry against today's prices, and the balance")
    p.add_argument("--offline", metavar="DIR", help="saved daily charts <SYM>-1d.json")
    p.add_argument("--now")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("remove", help="delete an entry (a typo)")
    p.add_argument("--id", type=int, required=True)
    a = ap.parse_args(argv)
    if not a.cmd:
        a.cmd, a.offline, a.now, a.json = "status", None, None, False
    if a.cmd == "close" and a.symbol is None and a.id is None:
        print("journal.py: close needs --symbol or --id", file=sys.stderr)
        return 1
    try:
        return {"add": cmd_add, "close": cmd_close, "status": cmd_status, "remove": cmd_remove}[a.cmd](a)
    except JournalError as e:
        print("journal.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
