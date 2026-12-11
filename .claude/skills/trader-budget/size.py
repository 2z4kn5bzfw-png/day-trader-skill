#!/usr/bin/env python3
"""Position sizing for trader-budget. Standard library only; the only network
call is the exchange rate from Yahoo when a stock is not in your currency.

Default mode: sizes ONE day trade from trader/plan.json (written by
trader-exit) to your budget and your max loss per trade, then writes one
bracket order (entry, stop-loss, take-profit) to trader/orders.json in the
shape of Alpaca's place_stock_order. It never places anything: trader-risk
checks the order and trader-broker asks you yes or no.

    python3 size.py                                  # trader/plan.json + trader/config.json
    python3 size.py --write                          # write trader/orders.json
    python3 size.py --limit                          # a limit order at the plan's entry
    python3 size.py --limit 364.00 --write           # a limit order at 364.00
    python3 size.py --now "2026-10-19 10:15" --json  # pin the clock (New York time)

How many shares. Whole shares by default: Alpaca takes no fractions in a
bracket. With --fractional (or "fractional": true) the same limits give
fractions rounded down to 6 decimals, as Trade Republic sells them; a
fraction is sized only (no bracket order is written).

    shares = floor of the smallest of
      max loss       max_loss_per_trade_usd / risk per share (entry minus stop)
      position cap   budget x max_position_pct / entry
      max order      max_order_usd / entry
      cash           (budget minus the cash buffer) / entry
                     (and no more than the cash in trader/portfolio.json, if you have one)

The entry it sizes at: a limit order's limit price; for a market order the
plan's entry, or the price in trader/prices.json if that is fresh (under 15
minutes old) and higher, because a price that ran up since the plan means a
bigger loss at the same stop. Zero shares (the stop is too far away for your
max loss) is a plain refusal: no order is written. So is a reward:risk under
min_reward_risk (the price ran toward the target since the plan).

Swing plans (trader-exit plan --hold-days N): sized the same way, but the
plan may be from an earlier day (until its exit_by), there is no flat-by, and
the bracket order is good-till-cancelled (gtc) instead of day.

Account currency and fees: your limits, cash and amounts are in
"account_currency" (default EUR). A stock in another currency (AAPL in USD,
7203.T in JPY, VOD.L in pence) is converted at the live Yahoo rate (EURUSD=X
and so on, fetched by run_plan; --fx pins it: EUR per 1 USD, per 1 GBP for
pence). "fee_per_order" (default EUR 1) is paid on the buy and on the sell:
the max-loss limit is (max loss - 2 fees) / risk a share and the cash limit
leaves the buy fee. The report shows the result in EUR at the target and the
stop with the euro 5 % weaker or stronger by the exit. trader-broker's broker
trades US stocks only, so a non-US plan is sized but no order is written.

Weights mode (kept from v1, no longer the headline): split a budget across a
list of stocks by weight.

    python3 size.py --weights AAPL=22.04,AXP=17.14,GOOGL=12.62,KO=10.86,BAC=9.20
    python3 size.py --targets my-weights.json --budget 5000 --write
    python3 size.py --weights ... --whole-shares --prices trader/prices.json

  1. cash buffer   budget x cash_buffer_pct stays in cash, never invested
  2. weights       renormalised to 100 over the stocks you keep (blocked
                   tickers are dropped first; --top N keeps the N biggest)
  3. cap           no stock gets more than max_position_pct of the budget;
                   anything over the cap is shared out to the others by
                   weight, again and again until nobody is over
  4. min order     a slice under min_order_usd is dropped and its weight
                   shared out, so you never place a $2 order
  5. rounding      whole dollars by default (--cents for cents); the rounding
                   dollar goes to the biggest position that is not capped
  6. whole shares  with --whole-shares or "fractional": false; needs prices

Money that cannot be invested is reported as "left idle", never hidden.
"""

import argparse
import datetime
import json
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import markets  # noqa: E402  exchanges and currencies (a copy is in each skill that needs one)

# v2 defaults: the contract's config.example.json. Missing keys fall back to these.
DEFAULTS = {
    "budget": None,
    "cash_buffer_pct": 10,
    "max_position_pct": 75,
    "max_order_usd": 4000,
    "min_order_usd": 5,
    "max_loss_per_trade_usd": 50,
    "max_daily_loss_usd": 150,
    "max_trades_per_day": 3,
    "max_orders_per_day": 10,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "no_entries_before": "09:45",
    "no_entries_after": "15:30",
    "flat_by": "15:55",
    "fractional": False,
    "broker": "alpaca",
    "paper": True,
    "blocked": [],
    "allow_options": False,
    "allow_margin": False,
    "allow_short": False,
    "pdt_guard": False,
    "account_currency": "EUR",
    "fee_per_order": 1.0,
}
EPS = 1e-9
FRESH_MINUTES = 15
SETUP_WORDS = {"orb": "opening-range breakout", "flag": "flag", "bounce": "oversold bounce"}


class SizeError(Exception):
    pass


# ---------------------------------------------------------------- time (New York, no tz files)

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """Hours from UTC for New York: -4 in daylight time, -5 otherwise.
    DST runs from 2:00 a.m. on the second Sunday of March to 2:00 a.m. on the
    first Sunday of November (US rule since 2007)."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))   # 2:00 EST
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))    # 2:00 EDT
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as New York time."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise SizeError("--now wants a time like \"2026-10-19 10:15\" (New York) or ...Z (UTC)")
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_utc(text):
    """"2026-10-19T14:52:13Z" -> naive UTC, or None."""
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return dt


def utc_iso(now_utc=None):
    now_utc = now_utc or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    return now_utc.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- inputs

def read_json(path, what):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise SizeError("no %s at %s" % (what, path))
    except json.JSONDecodeError as e:
        raise SizeError("%s is not valid JSON: %s" % (path, e))


def load_config(path):
    cfg = dict(DEFAULTS)
    if path and os.path.exists(path):
        cfg.update(read_json(path, "config"))
    return cfg


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_weights(data):
    """Accept a weights file, a {ticker: weight} dict or a list of rows.

    Returns [{"ticker", "name", "weight"}] with weight as a float."""
    if isinstance(data, dict) and "weights" in data:
        data = data["weights"]
    rows = []
    if isinstance(data, dict):
        for t, w in data.items():
            rows.append({"ticker": t, "name": "", "weight": w})
    elif isinstance(data, list):
        for i, r in enumerate(data):
            if not isinstance(r, dict):
                raise SizeError("weights[%d] is not an object" % i)
            t = r.get("ticker") or r.get("symbol")
            w = r.get("weight", r.get("weight_pct", r.get("pct")))
            if not t or w is None:
                raise SizeError("weights[%d] needs a ticker and a weight" % i)
            rows.append({"ticker": t, "name": r.get("name", ""), "weight": w})
    else:
        raise SizeError("weights must be a list or an object")
    out = []
    for r in rows:
        try:
            w = float(r["weight"])
        except (TypeError, ValueError):
            raise SizeError("weight for %s is not a number: %r" % (r["ticker"], r["weight"]))
        out.append({"ticker": str(r["ticker"]).strip().upper(), "name": r["name"] or "", "weight": w})
    return out


def weights_from_arg(text):
    """AAPL=22.04,AXP=17.14 -> {ticker: weight}"""
    out = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise SizeError("--weights wants TICKER=WEIGHT pairs, got %r" % part)
        t, w = part.split("=", 1)
        out[t.strip().upper()] = w.strip()
    return out


def load_prices(path):
    if not path:
        return {}
    data = read_json(path, "prices")
    prices = data.get("prices", data) if isinstance(data, dict) else {}
    out = {}
    for t, p in prices.items():
        try:
            out[str(t).upper()] = float(p)
        except (TypeError, ValueError):
            continue
    return out


def price_time(doc, sym):
    """When this symbol's price is from: the quote's own time (detail[sym].time), else when it
    was fetched (detail[sym].fetched), else the file's as_of."""
    det = ((doc or {}).get("detail") or {}).get(sym) or {}
    for key in ("time", "fetched"):
        t = parse_utc(det.get(key))
        if t:
            return t
    return parse_utc((doc or {}).get("as_of"))


def fresh_price(doc, sym, now_utc, minutes=FRESH_MINUTES):
    """(price, fetched_utc, fresh) for sym from a prices.json doc, or (None, None, False)."""
    if not isinstance(doc, dict):
        return None, None, False
    p = _f((doc.get("prices") or {}).get(sym))
    if p is None or p <= 0:
        return None, None, False
    t = price_time(doc, sym)
    if t is None:
        return p, None, False
    age = (now_utc - t).total_seconds()
    return p, t, -60 <= age <= minutes * 60


# ---------------------------------------------------------------- money helpers

def round_cent(x):
    """Round a price to the cent (half up)."""
    return math.floor(float(x) * 100 + 0.5 + EPS) / 100.0


def shares_for(usd, per_share):
    """Whole shares that fit in usd at per_share, in exact integer cents."""
    u, p = int(round(float(usd) * 100)), int(round(float(per_share) * 100))
    if p <= 0 or u <= 0:
        return 0
    return u // p


def shares_fx(usd, per_share):
    """Whole shares that fit in usd at a converted per_share (not rounded to the
    cent first: GBp 10 at 1.25 is $0.125, and rounding it to $0.12 would size
    past your max loss)."""
    u, p = float(usd), float(per_share)
    if p <= 0 or u <= 0:
        return 0
    return int(u / p + 1e-9)


def _price(x):
    """358.32 -> "358.32": Alpaca wants prices as strings."""
    return "%.2f" % round_cent(x)


def _num(x):
    """1250 -> "1250", 1118.13 -> "1118.13" (Alpaca wants these as strings)."""
    x = round(float(x), 2)
    if abs(x - round(x)) < 0.005:
        return str(int(round(x)))
    return "%.2f" % x


def money(x, cur="USD"):
    """$2,913.44 / EUR 2,913.44 / $50 (whole amounts drop the cents)."""
    x = float(x)
    sign = markets.CURRENCY_SIGNS.get(cur or "USD", (cur or "") + " ")
    if abs(x - round(x)) < 0.005:
        return sign + "{:,.0f}".format(round(x))
    return sign + "{:,.2f}".format(x)


FX_MOVES = (-0.05, 0.05)   # the euro (your account currency) 5 % weaker / stronger by the exit


# ---------------------------------------------------------------- plan mode (the default)

FRACTION_PLACES = 6     # Trade Republic and most fractional brokers: up to 6 decimals


def shares_frac(usd, per_share):
    """Fractional shares that fit in usd at per_share, rounded DOWN to 6 decimals
    (never up: one millionth more could cross your max loss)."""
    u, p = float(usd), float(per_share)
    if p <= 0 or u <= 0:
        return 0.0
    k = 10 ** FRACTION_PLACES
    return math.floor(u / p * k + 1e-6) / float(k)


def fmt_qty(q):
    """3 -> "3", 0.123400 -> "0.1234", 2.5 -> "2.5" (up to 6 decimals)."""
    q = float(q or 0)
    if abs(q - round(q)) < 1e-9:
        return "%d" % int(round(q))
    return ("%.6f" % q).rstrip("0").rstrip(".")


def shares_word(q):
    return "share" if abs(float(q or 0) - 1) < 1e-9 else "shares"


def size_trade(plan, cfg, budget=None, limit=None, price=None, cash=None, today=None, fx=None,
               fractional=None):
    """Pure function: one plan + your rules -> the sizing (a dict). qty may be 0.

    limit  the limit price for a limit order (None = market)
    price  a FRESH latest price; a market order is sized at the higher of it and the plan's entry
    cash   the cash in trader/portfolio.json, if there is one
    today  New York date (YYYY-MM-DD); a plan for another day is refused (a swing
           plan is good until its exit_by)
    fx     account currency per 1 unit of the plan's currency (per 1 GBP for pence)

    fractional  True: shares may be fractions (6 decimals, rounded down), as Trade
           Republic allows; None: the config's "fractional" (default false)

    Fees: fee_per_order (account currency, default EUR 1) is paid on the buy and on
    the sell, so the max loss at the stop includes both and the cash limit the buy's."""
    c = dict(DEFAULTS)
    c.update(cfg or {})
    if not isinstance(plan, dict):
        raise SizeError("the plan is not a JSON object")
    sym = str(plan.get("symbol") or "").strip().upper()
    if not sym:
        raise SizeError("the plan has no symbol (run trader-exit)")
    side = str(plan.get("side") or "buy").strip().lower()
    if side != "buy":
        raise SizeError("this pack sizes long (buy) day trades only; the plan says %r" % side)
    swing = plan.get("style") == "swing" or bool(plan.get("hold_days"))
    if swing:
        if today and plan.get("exit_by") and str(plan["exit_by"]) < today:
            raise SizeError("the swing plan ran until %s and today is %s: make a new plan with trader-exit"
                            % (plan["exit_by"], today))
    elif today and plan.get("date") and str(plan["date"]) != today:
        raise SizeError("the plan is for %s and today is %s in New York: make a new plan with trader-exit"
                        % (plan["date"], today))
    entry_plan, stop, target = _f(plan.get("entry")), _f(plan.get("stop")), _f(plan.get("target"))
    for name, v in (("entry", entry_plan), ("stop", stop), ("target", target)):
        if v is None or v <= 0:
            raise SizeError("the plan needs a positive %s (run trader-exit); a bracket order needs entry, "
                            "stop and target" % name)
    blocked = {str(b).upper() for b in (c.get("blocked") or [])}
    if sym in blocked:
        raise SizeError("%s is on your blocked list" % sym)

    budget = float(budget if budget is not None else (c.get("budget") or 0))
    if budget <= 0:
        raise SizeError("no budget: pass --budget or set \"budget\" in trader/config.json")
    buf_pct = float(c.get("cash_buffer_pct") or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct must be between 0 and 100")

    if limit is not None:
        ref, ref_from = round_cent(limit), "limit"
    elif price is not None and round_cent(price) > round_cent(entry_plan):
        ref, ref_from = round_cent(price), "price"
    else:
        ref, ref_from = round_cent(entry_plan), "plan"
    stop, target = round_cent(stop), round_cent(target)
    if stop >= ref:
        raise SizeError("the stop %s is not below the entry %s; a long trade needs its stop underneath"
                        % (_price(stop), _price(ref)))
    if target <= ref:
        raise SizeError("the target %s is not above the entry %s: the move has already happened. "
                        "Skip it or make a new plan with trader-exit" % (_price(target), _price(ref)))
    risk_c = int(round((ref - stop) * 100))
    reward_c = int(round((target - ref) * 100))
    risk = risk_c / 100.0
    cur = plan.get("currency") or markets.currency_of(sym) or "USD"
    acct = str(c.get("account_currency") or "USD")
    fee = float(c.get("fee_per_order") or 0)
    if fee < 0:
        raise SizeError("fee_per_order cannot be negative")
    unit = 1.0
    if cur != acct:
        if fx is None or float(fx) <= 0:
            raise SizeError("%s trades in %s and your limits are in %s: no exchange rate (size.py fetches %s "
                            "from Yahoo; offline pass --fx RATE, %s per 1 %s)" % (
                                sym, cur, acct, markets.fx_pair(acct, cur), acct, "GBP" if cur == "GBp" else cur))
        unit = float(fx) / (100.0 if cur == "GBp" else 1.0)

    frac = bool(c.get("fractional")) if fractional is None else bool(fractional)
    fit = shares_frac if frac else (shares_for if unit == 1.0 else shares_fx)

    def M(x):
        return money(x, acct)

    def px(x):
        if unit == 1.0:
            return _price(x) if cur == "USD" else markets.money(x, cur)
        return "%s (%s)" % (markets.money(x, cur), M(x * unit))

    cash_buffer = round(budget * buf_pct / 100.0, 2)
    available = budget - cash_buffer
    cash_note = "budget %s minus the %s cash buffer" % (M(budget), M(cash_buffer))
    if cash is not None and cash - cash_buffer < available - 0.005:
        available = cash - cash_buffer
        cash_note = "cash %s in trader/portfolio.json minus the %s buffer" % (M(cash), M(cash_buffer))
    available = max(round(available, 2), 0.0)
    fees = round(2 * fee, 2)

    limits = []
    max_loss = _f(c.get("max_loss_per_trade_usd"))
    if max_loss:
        limits.append({"name": "max loss", "usd": max_loss, "per": risk,
                       "shares": fit(max_loss - fees, risk * unit) if max_loss > fees else 0,
                       "how": ("%s max loss / %s risk a share" % (M(max_loss), px(risk))) if not fees else
                       ("(%s max loss - %s fees) / %s risk a share" % (M(max_loss), M(fees), px(risk)))})
    cap_pct = _f(c.get("max_position_pct"))
    if cap_pct:
        cap = round(budget * cap_pct / 100.0, 2)
        limits.append({"name": "position cap", "usd": cap, "per": ref, "shares": fit(cap, ref * unit),
                       "how": "%s%% of %s = %s / %s" % (_num(cap_pct), M(budget), M(cap), px(ref))})
    max_order = _f(c.get("max_order_usd"))
    if max_order:
        limits.append({"name": "max order", "usd": max_order, "per": ref, "shares": fit(max_order, ref * unit),
                       "how": "%s / %s" % (M(max_order), px(ref))})
    limits.append({"name": "cash", "usd": available, "per": ref, "shares": fit(available - fee, ref * unit),
                   "how": ("%s = %s / %s" % (cash_note, M(available), px(ref))) if not fee else
                   ("%s = %s, minus the %s buy fee / %s" % (cash_note, M(available), M(fee), px(ref)))})

    qty = max(0, min(l["shares"] for l in limits))
    whole = abs(qty - round(qty)) < 1e-9
    bound = [l["name"] for l in limits if l["shares"] == qty]
    for l in limits:
        l["binds"] = l["name"] == bound[0]
    cost = round(qty * ref * unit, 2)
    loss = round(qty * risk * unit + (fees if qty else 0), 2)
    refusal = None
    if qty == 0:
        if bound[0] == "max loss" and frac:
            refusal = ("your %s max loss does not even cover the %s fees. No order."
                       % (M(max_loss), M(fees)))
        elif bound[0] == "max loss":
            refusal = ("one share risks %s (entry %s minus stop %s)%s, more than your %s max loss per trade. "
                       "No order. Skip this trade, or plan a closer stop with trader-exit."
                       % (M(risk * unit), px(ref), px(stop), (" plus %s fees" % M(fees)) if fees else "",
                          M(max_loss)))
        else:
            refusal = ("one share of %s costs %s, more than your %s limit (%s). No order."
                       % (sym, M(ref * unit), bound[0], limits[[l["name"] for l in limits].index(bound[0])]["how"]))
    elif _f(c.get("min_reward_risk")) and reward_c < _f(c["min_reward_risk"]) * risk_c - EPS:
        refusal = ("reward:risk %.2f (target %s, entry %s, stop %s) is under your minimum %s, so trader-risk "
                   "would block it. No order. Skip it, or make a new plan with trader-exit."
                   % (reward_c / float(risk_c), _price(target), _price(ref), _price(stop), _num(c["min_reward_risk"])))
    elif cost < float(c.get("min_order_usd") or 0) - 0.005:
        refusal = ("%s %s of %s is %s, under your %s minimum order. No order."
                   % (fmt_qty(qty), shares_word(qty), sym, M(cost), M(c["min_order_usd"])))
    elif markets.exchange_of(sym) != "NYSE":
        refusal = ("sized only: trader-broker's broker trades US stocks, so no order is written for %s. "
                   "Use the size with your own broker, or log it with trader-journal." % sym)
    elif not whole:
        refusal = ("sized only: %s shares is a fraction, and a bracket order (entry, stop and target in "
                   "one) takes whole shares, so no order is written. At a broker that sells fractions "
                   "(Trade Republic: buy by amount, about %s) set the stop yourself, or log it with "
                   "trader-journal." % (fmt_qty(qty), M(cost)))
    return {
        "symbol": sym, "side": "buy", "setup": plan.get("setup", ""), "date": plan.get("date"),
        "entry_time": plan.get("entry_time", ""), "entry_plan": round_cent(entry_plan),
        "entry": ref, "entry_from": ref_from, "stop": stop, "target": target,
        "risk_per_share": risk, "reward_risk": round(reward_c / float(risk_c), 2),
        "stop_label": plan.get("stop_label", ""), "target_label": plan.get("target_label", ""),
        "budget": budget, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer, "cash_available": available,
        "max_loss_per_trade_usd": max_loss, "limits": limits, "qty": qty if frac else int(qty),
        "fractional": frac, "bound_by": bound[0],
        "cost": cost, "max_loss": loss,
        "flat_by": None if swing else (plan.get("flat_by") or c.get("flat_by")),
        "order_type": "limit" if limit is not None else "market", "refusal": refusal,
        "swing": swing, "hold_days": plan.get("hold_days"), "exit_by": plan.get("exit_by"),
        "currency": cur, "account_currency": acct, "fx": None if unit == 1.0 else float(fx),
        "fee_per_order": fee, "fees": fees if qty else 0.0,
        "fx_effect": fx_effect(qty, ref, stop, target, unit, fees) if unit != 1.0 and qty else [],
    }


def fx_effect(qty, entry, stop, target, unit, fees):
    """What the exchange rate does to the result in your currency: the profit at the
    target and the loss at the stop with today's rate, and with your currency 5 %
    weaker or stronger by the exit (fees included)."""
    out = []
    for move in (0.0,) + FX_MOVES:
        u = unit / (1 + move)
        out.append({"account_ccy_move": move,
                    "at_target": round(qty * (target * u - entry * unit) - fees, 2),
                    "at_stop": round(qty * (stop * u - entry * unit) - fees, 2)})
    return out


def bracket_order(s):
    """The one proposed order, Alpaca place_stock_order fields (strings) plus why and plan."""
    if s["refusal"] or s["qty"] <= 0:
        return None
    o = {"symbol": s["symbol"], "side": "buy", "qty": str(int(s["qty"])), "type": s["order_type"],
         "time_in_force": "gtc" if s.get("swing") else "day"}
    if s["order_type"] == "limit":
        o["limit_price"] = _price(s["entry"])
    setup = SETUP_WORDS.get(s["setup"], s["setup"] or "day trade")
    why = ("%s on %s: %d shares, bound by your %s (%d x %s = %s at the stop)"
           % (setup, s["symbol"], s["qty"], {"max loss": "%s max loss per trade" % money(s["max_loss_per_trade_usd"] or 0, s.get("account_currency")),
                                             "position cap": "position cap", "max order": "max order",
                                             "cash": "cash after the buffer"}[s["bound_by"]],
              s["qty"], _price(s["risk_per_share"]), money(s["max_loss"], s.get("account_currency"))))
    o.update({
        "order_class": "bracket",
        "take_profit_limit_price": _price(s["target"]),
        "stop_loss_stop_price": _price(s["stop"]),
        "why": why,
        "plan": {"entry": s["entry"], "stop": s["stop"], "target": s["target"],
                 "risk_per_share": s["risk_per_share"], "max_loss": s["max_loss"], "setup": s["setup"],
                 "entry_time": s["entry_time"], "flat_by": s["flat_by"]},
    })
    if s.get("swing"):
        o["plan"].update({"hold_days": s.get("hold_days"), "exit_by": s.get("exit_by")})
    return o


def plan_report(s, order, notes=()):
    lines = []
    acct = s.get("account_currency") or "USD"

    def M(x):
        return money(x, acct)
    cur = s.get("currency") or "USD"

    def P(x):
        return _price(x) if cur == "USD" else markets.money(x, cur)
    setup = SETUP_WORDS.get(s["setup"], s["setup"] or "setup")
    lines.append("%s buy, %s, entry %s%s" % (s["symbol"], setup, P(s["entry_plan"]),
                                            (" at " + s["entry_time"]) if s["entry_time"] else ""))
    lines.append("Stop %s%s. Target %s%s." % (P(s["stop"]), (": " + s["stop_label"]) if s["stop_label"] else "",
                                             P(s["target"]),
                                             (": " + s["target_label"]) if s["target_label"] else ""))
    for n in notes:
        lines.append(n)
    src = {"plan": "the plan's entry", "price": "the latest price, above the plan's entry",
           "limit": "your limit price"}[s["entry_from"]]
    lines.append("Sized at %s (%s). Risk %s a share (entry %s minus stop %s). Reward:risk %.2f."
                 % (P(s["entry"]), src, P(s["risk_per_share"]), P(s["entry"]), P(s["stop"]),
                    s["reward_risk"]))
    if s.get("fx"):
        lines.append("Prices in %s; your limits in %s at %s %s per 1 %s." % (
            s["currency"], s["account_currency"], ("%.4f" % s["fx"]) if s["fx"] >= 0.01 else "%.6f" % s["fx"],
            s["account_currency"], "GBP" if s["currency"] == "GBp" else s["currency"]))
    if s.get("fee_per_order"):
        lines.append("Order fee %s on the buy and %s on the sell: %s a round trip, counted in the max loss."
                     % (M(s["fee_per_order"]), M(s["fee_per_order"]), M(2 * s["fee_per_order"])))
    if s.get("swing"):
        lines.append("Swing plan: hold up to %s trading days%s." % (
            s.get("hold_days") or "?", (", out by the close on %s" % s["exit_by"]) if s.get("exit_by") else ""))
    lines.append("")
    lines.append("Limits (%s; the smallest one wins):" % (
        "fractional shares, 6 decimals rounded down" if s.get("fractional") else "whole shares"))
    for l in s["limits"]:
        lines.append("  %-13s %-58s %3s shares%s" % (l["name"], l["how"], fmt_qty(l["shares"]),
                                                      "  <- binds" if l["binds"] else ""))
    lines.append("")
    sized_only = order is None and s["qty"] > 0 and str(s["refusal"] or "").startswith("sized only")
    if order is None and not sized_only:
        lines.append("No order: " + s["refusal"])
        lines.append("Education and tooling, not financial advice.")
        return "\n".join(lines)
    if sized_only:
        lines += size_lines(s)
        lines.append("No order: " + s["refusal"])
        lines.append("Education and tooling, not financial advice.")
        return "\n".join(lines)
    lines += size_lines(s)
    lines.append("A stop is an order, not a promise: in a fast market it can fill below %s." % P(s["stop"]))
    lines.append("")
    lines.append("Proposed bracket order (place_stock_order arguments, nothing has been placed):")
    how = "limit %s" % order["limit_price"] if order["type"] == "limit" else "market"
    lines.append("  buy %s %s, %s, %s, take-profit %s, stop-loss %s"
                 % (order["qty"], order["symbol"], how, order["time_in_force"], order["take_profit_limit_price"],
                    order["stop_loss_stop_price"]))
    if s["flat_by"]:
        lines.append("Flat by %s New York: anything still open then gets closed (trader-alerts rings, "
                     "trader-broker flatten)." % s["flat_by"])
    lines.append("")
    lines.append("Next: trader-risk checks it, then trader-broker asks you yes or no.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


def size_lines(s):
    """The size, the cost and the max loss, in your account currency, plus the
    exchange-rate effect for a stock in another currency."""
    acct = s.get("account_currency") or "USD"
    m = lambda x: money(x, acct)  # noqa: E731
    fee_txt = (" + %s fees" % m(s["fees"])) if s.get("fees") else ""
    if s.get("fx"):
        cur = s["currency"]
        unit = s["fx"] / (100.0 if cur == "GBp" else 1.0)
        out = ["Size: %s %s of %s = %s (%s) at %s. Max loss at the stop: %s x %s%s = %s."
               % (fmt_qty(s["qty"]), shares_word(s["qty"]), s["symbol"], m(s["cost"]),
                  markets.money(s["qty"] * s["entry"], cur), markets.money(s["entry"], cur), fmt_qty(s["qty"]),
                  m(s["risk_per_share"] * unit), fee_txt, m(s["max_loss"]))]
    else:
        cur = s.get("currency") or "USD"
        P = (lambda x: _price(x)) if cur == "USD" else (lambda x: markets.money(x, cur))  # noqa: E731
        out = ["Size: %s %s of %s = %s at %s. Max loss at the stop: %s x %s%s = %s."
               % (fmt_qty(s["qty"]), shares_word(s["qty"]), s["symbol"], m(s["cost"]), P(s["entry"]),
                  fmt_qty(s["qty"]), P(s["risk_per_share"]), fee_txt, m(s["max_loss"]))]
    fe = s.get("fx_effect") or []
    if fe:
        out.append("Exchange rate (%s per %s), result in %s after fees:" % (
            acct, "GBP" if s["currency"] == "GBp" else s["currency"], acct))
        for x in fe:
            word = ("today's rate" if not x["account_ccy_move"] else
                    "%s %d %% %s" % (acct, abs(round(100 * x["account_ccy_move"])),
                                     "weaker" if x["account_ccy_move"] < 0 else "stronger"))
            out.append("  %-18s at the target %11s   at the stop %11s" % (word, m(x["at_target"]), m(x["at_stop"])))
        out.append("A stronger %s shrinks a gain in %s and deepens a loss; a weaker one does the opposite."
                   % (acct, s["currency"] if s["currency"] != "GBp" else "GBP"))
    return out


# ---------------------------------------------------------------- weights mode (v1)

def normalise(rows, blocked=(), top=None):
    """Drop blocked and non-positive weights, keep the top N, renormalise to 100."""
    blocked = {str(b).upper() for b in (blocked or [])}
    dropped, keep, seen = [], [], set()
    for r in rows:
        if r["ticker"] in seen:
            raise SizeError("%s is listed twice in the weights" % r["ticker"])
        seen.add(r["ticker"])
        if r["ticker"] in blocked:
            dropped.append({"ticker": r["ticker"], "reason": "on your blocked list"})
        elif r["weight"] <= 0:
            dropped.append({"ticker": r["ticker"], "reason": "weight is zero or negative"})
        else:
            keep.append(dict(r))
    keep.sort(key=lambda r: -r["weight"])
    if top:
        for r in keep[top:]:
            dropped.append({"ticker": r["ticker"], "reason": "outside the top %d" % top})
        keep = keep[:top]
    total = sum(r["weight"] for r in keep)
    for r in keep:
        r["source_weight"] = r["weight"]
        r["weight"] = 100.0 * r["weight"] / total if total else 0.0
    return keep, dropped


def allocate(rows, investable, cap):
    """Exact (unrounded) dollars per ticker with the cap enforced.

    Proportional to weight; any stock over the cap is pinned at the cap and
    the rest of the money is shared over the others, repeated until no stock
    is over. Returns ({ticker: dollars}, set of capped tickers)."""
    alloc, capped = {}, set()
    active = [r for r in rows]
    money_left = investable
    while active:
        wsum = sum(r["weight"] for r in active)
        trial = {r["ticker"]: money_left * r["weight"] / wsum for r in active}
        over = [r for r in active if trial[r["ticker"]] > cap + EPS]
        if not over:
            alloc.update(trial)
            break
        for r in over:
            alloc[r["ticker"]] = cap
            capped.add(r["ticker"])
            money_left -= cap
        active = [r for r in active if r["ticker"] not in capped]
        if money_left <= EPS:
            for r in active:
                alloc[r["ticker"]] = 0.0
            break
    return alloc, capped


def round_to_unit(exact, capped, order, cap, unit):
    """Round to whole dollars (unit 1) or cents (unit 0.01) and keep the total.

    The total placed is the exact total rounded DOWN to the unit, so it never
    spends money you do not have. Each slice is rounded to the nearest unit,
    then the difference (usually one unit) goes to the biggest stock that is
    not capped, then the next, never pushing anyone over the cap."""
    def units(x):
        return int(math.floor(x / unit + EPS))

    cap_u = units(cap)
    total_u = units(sum(exact.values()))
    out = {}
    for t, v in exact.items():
        out[t] = cap_u if t in capped else int(math.floor(v / unit + 0.5 + EPS))
    diff = total_u - sum(out.values())
    takers = [t for t in order if t not in capped]
    guard = 0
    while diff != 0 and takers and guard < 100000:
        moved = False
        for t in takers:
            if diff == 0:
                break
            if diff > 0 and out[t] + 1 <= cap_u:
                out[t] += 1
                diff -= 1
                moved = True
            elif diff < 0 and out[t] > 0:
                out[t] -= 1
                diff += 1
                moved = True
        if not moved:
            break
        guard += 1
    return {t: round(u * unit, 2) for t, u in out.items()}


def whole_shares(dollars, prices, order, cap, cash):
    """Whole shares: floor each slice, then buy one more share at a time for the
    stock furthest below its slice while cash lasts and the cap holds."""
    shares = {}
    for t in order:
        shares[t] = int(math.floor(dollars[t] / prices[t] + EPS)) if dollars[t] > 0 else 0
    spent = sum(shares[t] * prices[t] for t in order)
    left = cash - spent
    while True:
        best, gap = None, None
        for t in order:
            p = prices[t]
            if p > left + EPS or (shares[t] + 1) * p > cap + EPS:
                continue
            g = dollars[t] - shares[t] * p
            if best is None or g > gap + EPS:
                best, gap = t, g
        if best is None:
            break
        shares[best] += 1
        left -= prices[best]
    return shares


def size(rows, cfg, budget=None, prices=None, whole=None, cents=False, top=None):
    """Weights mode. Pure function: weights + rules -> the full sizing result (a dict)."""
    budget = float(budget if budget is not None else (cfg.get("budget") or 0))
    if budget <= 0:
        raise SizeError("no budget: pass --budget or set \"budget\" in trader/config.json")
    buf_pct = float(cfg.get("cash_buffer_pct", 10))
    cap_pct = float(cfg.get("max_position_pct", 25))
    min_order = float(cfg.get("min_order_usd", 5) or 0)
    if not 0 <= buf_pct < 100:
        raise SizeError("cash_buffer_pct must be between 0 and 100")
    if not 0 < cap_pct <= 100:
        raise SizeError("max_position_pct must be above 0 and at most 100")
    if whole is None:
        whole = not cfg.get("fractional", True)
    prices = prices or {}
    acct = str(cfg.get("account_currency") or "USD")

    keep, dropped = normalise(rows, cfg.get("blocked"), top)
    if not keep:
        raise SizeError("nothing to size: no weights left after the blocked list")

    cash_buffer = round(budget * buf_pct / 100.0, 2)
    investable = round(budget - cash_buffer, 2)
    cap = round(budget * cap_pct / 100.0, 2)
    unit = 0.01 if (cents or whole) else 1.0

    if whole:
        missing = [r["ticker"] for r in keep if not prices.get(r["ticker"])]
        if missing:
            raise SizeError("whole shares need a price for: %s (add them to trader/prices.json, "
                            "e.g. with trader-alerts: alerts.py quote %s --write)"
                            % (", ".join(missing), " ".join(missing)))

    while True:
        live = [dict(r) for r in keep]
        tot = sum(r["source_weight"] for r in live)
        for r in live:
            r["weight"] = 100.0 * r["source_weight"] / tot
        exact, capped = allocate(live, investable, cap)
        order = [r["ticker"] for r in sorted(live, key=lambda r: -exact[r["ticker"]])]
        dollars = round_to_unit(exact, capped, order, cap, unit)
        shares = None
        if whole:
            shares = whole_shares(dollars, prices, order, cap, sum(dollars.values()))
            dollars = {t: round(shares[t] * prices[t], 2) for t in order}
        small = [r for r in live if dollars[r["ticker"]] < min_order - EPS]
        if not small:
            break
        worst = min(small, key=lambda r: (r["source_weight"], r["ticker"]))
        if whole and shares is not None and shares[worst["ticker"]] == 0 and prices.get(worst["ticker"], 0) > 0:
            reason = ("one share costs %s, more than its slice; it cannot be bought in whole shares"
                      % money(prices[worst["ticker"]], acct))
        else:
            reason = "its slice (%s) is under your %s minimum order" % (
                money(dollars[worst["ticker"]], acct), money(min_order, acct))
        dropped.append({"ticker": worst["ticker"], "reason": reason})
        keep = [r for r in keep if r["ticker"] != worst["ticker"]]
        if not keep:
            raise SizeError("every slice is under your minimum order; raise the budget or hold fewer stocks")

    positions = []
    for r in sorted(live, key=lambda r: -r["weight"]):
        t = r["ticker"]
        p = {"ticker": t, "name": r["name"], "weight": round(r["weight"], 2),
             "source_weight": r["source_weight"], "dollars": dollars[t],
             "capped": t in capped}
        if prices.get(t):
            p["price"] = prices[t]
            p["shares"] = shares[t] if whole else round(dollars[t] / prices[t], 4)
        positions.append(p)
    invested = round(sum(p["dollars"] for p in positions), 2)
    return {
        "budget": budget, "cash_buffer_pct": buf_pct, "cash_buffer": cash_buffer,
        "investable": investable, "max_position_pct": cap_pct, "cap": cap,
        "min_order_usd": min_order, "whole_shares": bool(whole),
        "positions": positions, "invested": invested,
        "idle": round(investable - invested, 2), "dropped": dropped, "account_currency": acct,
    }


def orders_from(result, source=""):
    """Weights mode: proposed buy orders, one per position, in place_stock_order shape.
    The broker trades in dollars: with another account currency a notional amount
    is converted at result["fx"] (account currency per 1 USD)."""
    out = []
    acct = result.get("account_currency") or "USD"
    fx = result.get("fx")
    for p in result["positions"]:
        if p["dollars"] <= 0:
            continue
        why = "%.2f%% of the split" % p["weight"]
        if source:
            why = "%s, weights from %s" % (why, source)
        if p["capped"]:
            why += "; capped at %s%% of the %s budget" % (_num(result["max_position_pct"]),
                                                         money(result["budget"], acct))
        o = {"symbol": p["ticker"], "side": "buy"}
        if result["whole_shares"]:
            o["qty"] = str(int(p["shares"]))
        elif fx and acct != "USD":
            o["notional"] = _num(p["dollars"] / fx)
            why += "; %s = $%s at %.4f %s per USD" % (money(p["dollars"], acct), _num(p["dollars"] / fx), fx, acct)
        else:
            o["notional"] = _num(p["dollars"])
        o.update({"type": "market", "time_in_force": "day", "why": why})
        out.append(o)
    return out


def report(result, orders, source=""):
    """Weights mode table."""
    r = result
    lines = []
    acct = r.get("account_currency") or "USD"

    def money_(x):
        return money(x, acct)
    if source:
        lines.append("Weights from: %s" % source)
    if r.get("fx"):
        lines.append("Amounts in %s; the broker's orders in dollars at %.4f %s per 1 USD." % (acct, r["fx"], acct))
    lines.append("Budget %s, cash buffer %s%% = %s, investing %s, cap %s%% = %s per stock"
                 % (money_(r["budget"]), _num(r["cash_buffer_pct"]), money_(r["cash_buffer"]),
                    money_(r["investable"]), _num(r["max_position_pct"]), money_(r["cap"])))
    lines.append("")
    has_price = any("price" in p for p in r["positions"])
    head = "%-7s %-22s %8s %11s" % ("ticker", "name", "weight", "dollars" if acct == "USD" else acct.lower())
    if has_price:
        head += " %10s %10s" % ("price", "shares")
    lines.append(head + "  note")
    for p in r["positions"]:
        row = "%-7s %-22s %7.2f%% %11s" % (p["ticker"], (p["name"] or "")[:22], p["weight"], money_(p["dollars"]))
        if has_price:
            row += " %10s %10s" % (money(p["usd_price"], "USD") if p.get("usd_price") else money_(p["price"]) if "price" in p else "", p.get("shares", ""))
        if p["capped"]:
            row += "  capped at %s%%" % _num(r["max_position_pct"])
        lines.append(row)
    lines.append("%-7s %-22s %8s %11s" % ("", "invested", "", money_(r["invested"])))
    lines.append("%-7s %-22s %8s %11s" % ("", "cash buffer", "", money_(r["cash_buffer"])))
    lines.append("%-7s %-22s %8s %11s" % ("", "left idle", "", money_(r["idle"])))
    if r["idle"] >= 1:
        lines.append("")
        lines.append("Left idle %s: %s" % (money_(r["idle"]), (
            "whole shares do not divide evenly" if r["whole_shares"]
            else "every stock is at its cap; add stocks or raise max_position_pct")))
    for d in r["dropped"]:
        lines.append("Dropped %s: %s" % (d["ticker"], d["reason"]))
    lines.append("")
    lines.append("Proposed orders (place_stock_order arguments, nothing has been placed):")
    for o in orders:
        amount = ("notional \"%s\"" % o["notional"]) if "notional" in o else ("qty \"%s\"" % o["qty"])
        lines.append("  %s %s %s, %s, %s" % (o["side"], o["symbol"], amount, o["type"], o["time_in_force"]))
    lines.append("")
    lines.append("These buys have no stop. trader-risk blocks them while \"require_stop\" is true and applies "
                 "your day-trade limits to every buy.")
    lines.append("Next: trader-risk checks every order, then trader-broker asks you yes or no for each one.")
    lines.append("Education and tooling, not financial advice.")
    return "\n".join(lines)


# ---------------------------------------------------------------- orders file

def write_orders(path, orders, cfg, source="", now_utc=None):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    doc = {
        "created_by": "trader-budget",
        "created_at": utc_iso(now_utc),
        "status": "proposed",
        "paper": bool(cfg.get("paper", True)),
        "note": ("Proposals only. Nothing is placed until trader-risk passes each order "
                 "and you say yes to it in the chat."),
        "source": source,
        "orders": orders,
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- main

def run_plan(a, cfg):
    now = parse_now(a.now)
    today = to_eastern(now).date().isoformat()
    plan = read_json(a.plan, "plan (run trader-exit first, or use --weights for a split)")
    limit = None
    if a.limit is not None:
        if a.limit == "plan":
            limit = _f((plan or {}).get("entry"))
        else:
            limit = _f(a.limit)
            if limit is None or limit <= 0:
                raise SizeError("--limit wants a price, like --limit 364.00")
    sym = str((plan or {}).get("symbol") or "").upper()
    notes, price = [], None
    ppath = a.prices or ("trader/prices.json" if os.path.exists("trader/prices.json") else None)
    if ppath and limit is None and sym:
        pdoc = read_json(ppath, "prices")
        p, t, fresh = fresh_price(pdoc, sym, now)
        if p is not None and fresh:
            price = p
            if round_cent(p) > round_cent(_f(plan.get("entry")) or 0):
                notes.append("%s last %s (as of %s New York) is above the plan's entry %s, so the risk "
                             "is bigger: sized at %s." % (sym, _price(p), to_eastern(t).strftime("%H:%M"),
                                                          _price(plan.get("entry")), _price(p)))
        elif p is not None:
            notes.append("%s in %s is %s: not used (older than %d minutes). Sized at the plan's entry."
                         % (sym, ppath, ("from " + to_eastern(t).strftime("%Y-%m-%d %H:%M") + " New York")
                            if t else "undated", FRESH_MINUTES))
    cash = None
    if a.portfolio and os.path.exists(a.portfolio):
        pf = read_json(a.portfolio, "portfolio")
        cash = _f(pf.get("cash")) if isinstance(pf, dict) else None
    if isinstance(plan, dict) and plan.get("symbol") and markets.exchange_of(plan["symbol"]) not in (None, "NYSE"):
        today = markets.market_status(markets.exchange_of(plan["symbol"]), now)["date"]
    fx = a.fx
    if fx is None and isinstance(plan, dict) and sym:
        cur = plan.get("currency") or markets.currency_of(sym) or "USD"
        acct = str(cfg.get("account_currency") or "USD")
        if ("GBP" if cur == "GBp" else cur) != acct:
            try:
                q = markets.fetch_fx(acct, cur)
            except markets.FXError as e:
                raise SizeError(str(e))
            fx = q["rate"]
            notes.append("Exchange rate from Yahoo: %s %s (%s per 1 %s = %.6g)%s." % (
                q["pair"], q["pair_price"], acct, "GBP" if cur == "GBp" else cur, fx,
                (", as of " + q["time"]) if q.get("time") else ""))
    frac = True if a.fractional else (False if a.whole_shares else None)
    s = size_trade(plan, cfg, a.budget, limit, price, cash, today, fx, frac)
    order = bracket_order(s)
    if order and a.write:
        src = "trader/plan.json (%s %s %s)" % (s["symbol"], s["setup"] or "plan", s["date"] or today)
        write_orders(a.write, [order], cfg, src, now)
    if a.json:
        print(json.dumps({"sizing": s, "orders": [order] if order else [], "notes": notes}, indent=2))
    else:
        print(plan_report(s, order, notes))
        if order and a.write:
            print("Wrote 1 proposed bracket order to %s" % a.write)
    return 0 if order else 1


def run_weights(a, cfg):
    source = ""
    if a.weights:
        rows = parse_weights(weights_from_arg(a.weights))
    else:
        data = read_json(a.targets, "weights file")
        rows = parse_weights(data)
        if isinstance(data, dict):
            source = data.get("source", "")
    prices = load_prices(a.prices)
    if not prices and os.path.exists("trader/prices.json") and not a.prices:
        prices = load_prices("trader/prices.json")
    whole = True if a.whole_shares else None
    acct = str(cfg.get("account_currency") or "USD")
    fx = None
    if acct != "USD":
        fx = a.fx
        if fx is None:
            try:
                fx = markets.fetch_fx(acct, "USD")["rate"]
            except markets.FXError as e:
                raise SizeError(str(e))
        usd = dict(prices)
        prices = {t: p * fx for t, p in prices.items()}
    result = size(rows, cfg, a.budget, prices, whole, a.cents, a.top)
    if fx is not None:
        result["fx"] = fx
        for p in result["positions"]:
            if p["ticker"] in usd:
                p["usd_price"] = usd[p["ticker"]]
    orders = orders_from(result, source)
    if a.write:
        write_orders(a.write, orders, cfg, source, parse_now(a.now))
    if a.json:
        print(json.dumps({"result": result, "orders": orders}, indent=2))
    else:
        print(report(result, orders, source))
        if a.write:
            print("Wrote %d proposed orders to %s" % (len(orders), a.write))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Size a day trade to your budget and max loss (trader-budget).")
    ap.add_argument("--plan", default="trader/plan.json", help="the trade plan (default trader/plan.json)")
    ap.add_argument("--config", default="trader/config.json", help="rules (default trader/config.json)")
    ap.add_argument("--budget", type=float, help="override the budget in the config")
    ap.add_argument("--limit", nargs="?", const="plan", metavar="PRICE",
                    help="a limit order instead of market, at the plan's entry or at PRICE")
    ap.add_argument("--prices", help="prices JSON (default trader/prices.json if it exists)")
    ap.add_argument("--portfolio", default="trader/portfolio.json",
                    help="your account; its cash caps the size if it exists")
    ap.add_argument("--now", help="pretend it is this New York time, e.g. \"2026-10-19 10:15\"")
    ap.add_argument("--fx", type=float, help="account currency per 1 unit of the plan's currency (default: "
                    "fetched from Yahoo, e.g. EURUSD=X)")
    ap.add_argument("--write", nargs="?", const="trader/orders.json", metavar="PATH",
                    help="write the proposed order (default trader/orders.json)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of the report")
    g = ap.add_argument_group("weights mode (split a budget across a list)")
    g.add_argument("--weights", help="inline weights: AAPL=22.04,AXP=17.14")
    g.add_argument("--targets", help="a weights file: {\"weights\": [{\"ticker\", \"weight\"}]}")
    g.add_argument("--top", type=int, help="keep only the N biggest weights")
    ap.add_argument("--fractional", action="store_true", help="allow fractions of a share (6 decimals), as "
                    "Trade Republic does; same as \"fractional\": true in the config")
    g.add_argument("--whole-shares", action="store_true", help="whole shares only (weights mode needs "
                   "--prices); in plan mode it overrides \"fractional\": true")
    g.add_argument("--cents", action="store_true", help="size to the cent instead of whole dollars")
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
        if a.weights or a.targets:
            return run_weights(a, cfg)
        if a.top or a.cents:
            raise SizeError("--top and --cents work with --weights or --targets")
        if a.fractional and a.whole_shares:
            raise SizeError("--fractional and --whole-shares contradict each other: pick one")
        return run_plan(a, cfg)
    except SizeError as e:
        print("size.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
