#!/usr/bin/env python3
"""Time Machine for trader-timemachine. Standard library only.

Replays a planned day trade before you risk a dollar: 10,000 simulated runs of
the rest of the session from your entry, plus the same rule on every past
session in the data.

    python3 timemachine.py run                          # trader/plan.json, 10,000 replays, seed 19
    python3 timemachine.py run --write                  # also save trader/timemachine.json
    python3 timemachine.py run --until 15:55            # stop each replay at your flat-by time
    python3 timemachine.py run --seed 7 --replays 20000 --json
    python3 timemachine.py run --symbol TSLA --date 2026-10-19 --entry 364.18 \\
        --stop 358.32 --target 370.04 --entry-time "10:15 AM"
    python3 timemachine.py chart                        # ASCII fan chart of the replays
    python3 timemachine.py chart --from trader/timemachine.json

How the replays work (the reel's sim.py, same algorithm, same random draws):
  1. Fetch 60 days of 5-minute bars (Yahoo v8 chart, range=60d interval=5m;
     one request). Keep only FULL sessions before the plan's date: 78 bars,
     9:30 to 4:00 New York time. Half days, gaps and today are left out.
  2. The pool: for every bar slot 1..77 of the day, each past session's bar as
     ratios to the previous bar's close: (open, high, low, close) / prev close.
  3. One replay starts at the entry price and walks the rest of the session.
     For each bar i it picks a slot j = i + randint(-window, window), kept in
     1..77, then one past bar from pool[j] (random.choice), and scales it to
     the current price. The stop is checked before the target in every bar,
     so a bar that touches both counts as the stop (the conservative call).
  4. Outcomes: "target" or "stop" (whichever was touched first), or "neither"
     when the trade is still open at --until (default 16:00, the close, or
     13:00 on an NYSE early-close day).
     "green" = target first, or above the entry at --until (below for a sell).
     R = the target's R at the target, -1 at the stop, otherwise
     (price at --until - entry) / risk. A gap through the stop still counts
     -1R here; a real fill can be worse.
  5. The price at --until: median and the 5th to 95th percentile of all
     replays (pct(a, q) = sorted a at index int(q * n)). The fan chart uses a
     second run of 2,000 paths with the same seed. The histogram has 24 bins
     between the 1st and 99th percentile.
  6. History: the plan's own rule (an opening-range breakout with the same
     opening range, stop rule and target R) re-run on every one of those past
     full sessions, first close beyond the range = entry, same stop-first rule.

The verdict line looks at the replays that hit one side (target or stop) and
compares the target's share of them, target / (target + stop), with the share
that breaks even at the plan's target R: 1 / (1 + R), so 50 % at 1R and 33 % at
2R. The gap, in percentage points:
  less than 5 points    "Close to a coin flip" (1R) / "Close to break-even" (other R)
  5 to 15 points        "Leans toward the target" / "Leans toward the stop"
  15 points or more     "Strongly toward the target" / "Strongly toward the stop"
Below it: a note when more than 40 % of the replays hit neither (the price at
--until decides those), and the average R when its sign goes against the lean.

5-minute bars only: Yahoo keeps 60 days of 5-min bars but only about 7 days of
1-min bars, too few sessions for a fair pool. The run refuses with a plain
message when there are fewer than 20 full sessions or the entry bar is not in
the data. Same plan, same data and same --seed give the same numbers on any
machine. A simulation built from the stock's own recent bars is not a
prediction: earnings, news and halts can do what the last 60 days never did.

Costs and currency: the replays are per share in the stock's currency. On top,
the report sizes the trade the way trader-budget would (your trader/config.json:
max loss, budget, cash buffer, position cap; or --qty N), takes off the order
fee twice (fee_per_order, default EUR 1 on the buy and on the sell) and
converts into your account currency (account_currency, default EUR) at the
live Yahoo rate (EURUSD=X; --fx RATE pins it). The swing replays also draw the
exchange rate's move on the same past days as the stock's, so the result in
euros carries the currency's swings; the report splits off that part.

Without the trend: every replay is run a second time on the same days with the
pool's average daily move taken out (each day divided by exp(mean log close
change)). The gap between the two average R values is the part of the result
that only comes from the stock having gone up (or down) in the past.

Data: https://query2.finance.yahoo.com/v8/finance/chart/<T>?range=60d&interval=5m
(unofficial and free, can lag; falls back to query1 on 429 or 5xx).
--offline FILE reads a saved chart JSON (.json or .json.gz) instead.
Times are New York (ET) wall-clock; --now "2026-10-19 10:15" pins the clock.
"""

import argparse
import datetime
import gzip
import json
import math
import os
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import markets  # noqa: E402  exchanges, clocks, calendars, macro dates (a copy is in each skill that needs one)

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
PAUSE = 0.5          # seconds between requests: be polite to free endpoints
BACKOFF = 5.0        # seconds to wait once after a 429
HOSTS = ("query2", "query1")
INTERVAL = 300       # 5-minute bars, in seconds
SESSION_BARS = 78    # 9:30 to 16:00 in 5-minute bars
OPEN_MIN = 9 * 60 + 30
CLOSE_MIN = 16 * 60
MIN_SESSIONS = 20
SAMPLE_PATHS = 160
BAND_PATHS = 2000
BAND_Q = (0.05, 0.25, 0.5, 0.75, 0.95)
HIST_BINS = 24
COIN_FLIP = 0.05     # verdict thresholds, see the docstring
STRONG = 0.15
MANY_NEITHER = 0.40
EPOCH = datetime.datetime(1970, 1, 1)
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
NYSE_EARLY_CLOSE = {  # 1:00 p.m. ET, from https://www.nyse.com/markets/hours-calendars (read 2026-10-13)
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}
EARLY_MIN = 13 * 60


class TMError(Exception):
    pass


# ---------------------------------------------------------------- time (copied from trader-alerts)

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
        raise TMError("--now wants a time like \"2026-10-19 10:15\" (New York) or ...Z (UTC)")
    if dt.tzinfo is None:
        return eastern_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def parse_clock(text, what):
    """'10:15 AM', '10:15am', '15:55' or '3:55' (a bare 1 to 8 o'clock means p.m.) -> minutes after midnight."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*(?:([AaPp])\.?\s*[Mm]\.?)?\s*$", str(text or ""))
    if not m:
        raise TMError("%s wants a New York time like 10:15 AM or 15:55, not %r" % (what, text))
    h, mi, ap = int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()
    if mi > 59 or h > 23 or (ap and not 1 <= h <= 12):
        raise TMError("%s %r is not a clock time" % (what, text))
    if ap == "p" and h != 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    elif not ap and 1 <= h <= 8:
        h += 12
    return h * 60 + mi


def clock12(minutes):
    h, m = divmod(minutes, 60)
    return "%d:%02d %s" % (h % 12 or 12, m, "AM" if h < 12 else "PM")


def clock24(minutes):
    return "%02d:%02d" % divmod(minutes, 60)


# ---------------------------------------------------------------- data

def chart_url(sym, host="query2"):
    return "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=60d&interval=5m" % (
        host, urllib.parse.quote(markets.yahoo_symbol(sym)))


def _sleep(seconds):
    time.sleep(seconds)


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_chart(sym, url_of=None):
    """One request for 60 days of 5-min bars. query2 first, one retry after a 429,
    then query1 on 429 or 5xx. url_of(sym, host) picks another chart (the swing
    replay's daily bars)."""
    last = None
    for n, host in enumerate(HOSTS):
        if n:
            _sleep(PAUSE)
        for attempt in (0, 1):
            url = (url_of or chart_url)(sym, host)
            try:
                return _get(url)
            except urllib.error.HTTPError as e:
                last = e.code
                try:
                    e.close()
                except Exception:
                    pass
                if e.code == 429 and attempt == 0:
                    _sleep(BACKOFF)
                    continue
                if e.code == 429 or e.code >= 500:
                    break
                if e.code == 404:
                    raise TMError("Yahoo has no chart for %s (HTTP 404): check the ticker" % sym.upper())
                raise TMError("Yahoo answered HTTP %d for %s" % (e.code, sym.upper()))
            except urllib.error.URLError as e:
                raise TMError("could not reach Yahoo: %s" % e.reason)
            except OSError as e:
                raise TMError("could not reach Yahoo: %s" % e)
    if last == 429:
        raise TMError("Yahoo is rate limiting (HTTP 429). Wait a minute and run it again.")
    raise TMError("Yahoo answered HTTP %s for %s on both hosts. Try again later." % (last, sym.upper()))


def read_offline(path, sym):
    """A saved Yahoo chart file (.json or .json.gz), or a folder holding <SYM>-60d5m.json(.gz)."""
    if os.path.isdir(path):
        for name in ("%s-60d5m.json" % sym.upper(), "%s-60d5m.json.gz" % sym.upper()):
            if os.path.exists(os.path.join(path, name)):
                path = os.path.join(path, name)
                break
        else:
            raise TMError("no %s-60d5m.json(.gz) in %s" % (sym.upper(), path))
    if not os.path.exists(path):
        raise TMError("no offline chart file %s" % path)
    opener = gzip.open if path.endswith(".gz") else open
    try:
        with opener(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    except OSError as e:
        raise TMError("could not read %s: %s" % (path, e))


def chart_result(text, sym):
    try:
        data = json.loads(text)
    except ValueError:
        raise TMError("Yahoo returned something that is not JSON for %s" % sym.upper())
    chart = data.get("chart") if isinstance(data, dict) else None
    if not isinstance(chart, dict):
        raise TMError("Yahoo returned something unexpected for %s" % sym.upper())
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise TMError("Yahoo has no data for %s: %s" % (sym.upper(), err.get("description") or "unknown ticker"))
    return res[0]


def parse_bars(result, now_utc):
    """Yahoo chart result -> (meta, bars, dropped). Regular-session 5-min bars only,
    oldest first. Dropped: bars with a missing price, bars off the 5-minute grid
    (the live tick, e.g. 10:49:45), bars not complete yet (now < start + 5 min,
    where now is the earlier of --now and the data's own regularMarketTime), and
    bars outside 9:30 to 16:00 New York time."""
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    cols = [q.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
    as_of = now_utc
    rmt = meta.get("regularMarketTime")
    if isinstance(rmt, (int, float)) and utc_of(rmt) < as_of:
        as_of = utc_of(rmt)
    dropped = {"no_price": 0, "off_grid": 0, "not_complete": 0, "outside_hours": 0}
    bars = {}
    for i, ts in enumerate(stamps):
        o, h, l, c, v = [col[i] if i < len(col) else None for col in cols]
        if ts is None or None in (o, h, l, c):
            dropped["no_price"] += 1
            continue
        ts = int(ts)
        if ts % INTERVAL:
            dropped["off_grid"] += 1
            continue
        start = utc_of(ts)
        local = to_eastern(start)
        mins = local.hour * 60 + local.minute - OPEN_MIN
        if mins < 0 or mins >= SESSION_BARS * 5:
            dropped["outside_hours"] += 1
            continue
        if start + datetime.timedelta(seconds=INTERVAL) > as_of:
            dropped["not_complete"] += 1
            continue
        bars[ts] = {"date": local.date().isoformat(), "slot": mins // 5, "start": local.strftime("%H:%M"),
                    "o": o, "h": h, "l": l, "c": c, "v": v or 0}
    return meta, [bars[t] for t in sorted(bars)], dropped


def split_sessions(bars):
    """{date: {slot: bar}}."""
    days = {}
    for b in bars:
        days.setdefault(b["date"], {})[b["slot"]] = b
    return days


def full_sessions(days, before):
    """Full sessions (all 78 bars) strictly before the plan's date, oldest first,
    and the short ones that were left out (half days, gaps)."""
    full, short = [], []
    for d in sorted(days):
        if d >= before:
            continue
        s = days[d]
        if len(s) == SESSION_BARS:
            full.append((d, [s[i] for i in range(SESSION_BARS)]))
        else:
            short.append({"date": d, "bars": len(s)})
    return full, short


# ---------------------------------------------------------------- the simulation (sim.py)

def build_pool(sessions):
    """pool[i] = every past session's bar i as (o, h, l, c) / bar i-1's close, in date order."""
    pool = [[] for _ in range(SESSION_BARS)]
    for _, D in sessions:
        for i in range(1, SESSION_BARS):
            pc = D[i - 1]["c"]
            pool[i].append((D[i]["o"] / pc, D[i]["h"] / pc, D[i]["l"] / pc, D[i]["c"] / pc))
    return pool


def pct(a, q):
    return a[min(len(a) - 1, int(q * len(a)))]


# ---------------------------------------------------------------- costs, currency, trend

COST_DEFAULTS = {"budget": 5000, "cash_buffer_pct": 10, "max_position_pct": 75, "max_order_usd": 4000,
                 "max_loss_per_trade_usd": 50, "account_currency": "EUR", "fee_per_order": 1.0,
                 "fractional": False}


def fmt_qty(q):
    """3 -> "3", 0.927690 -> "0.92769" (fractional shares, up to 6 decimals)."""
    q = float(q or 0)
    if abs(q - round(q)) < 1e-9:
        return "%d" % int(round(q))
    return ("%.6f" % q).rstrip("0").rstrip(".")


def _qty(q):
    """A share count for the JSON: int when whole, else 6 decimals."""
    q = float(q)
    return int(round(q)) if abs(q - round(q)) < 1e-9 else round(q, 6)


def load_costs_config(path):
    """trader/config.json (the trader-budget rules) over the defaults; amounts in account_currency."""
    c = dict(COST_DEFAULTS)
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except ValueError as e:
            raise TMError("%s is not valid JSON: %s" % (path, e))
        if isinstance(doc, dict):
            c.update({k: v for k, v in doc.items() if v is not None})
    return c


def trade_size(entry, risk, cfg, unit):
    """Shares the way trader-budget sizes them: the smallest of max loss
    (after both fees), position cap, max order and cash after the buffer and
    the buy fee. unit = account currency per 1 unit of the price. Whole shares,
    or fractions rounded down to 6 decimals with "fractional": true."""
    fee = float(cfg.get("fee_per_order") or 0)
    budget = float(cfg.get("budget") or 0)
    caps = []
    ml = float(cfg.get("max_loss_per_trade_usd") or 0)
    if ml:
        caps.append(max(0.0, ml - 2 * fee) / (risk * unit))
    if budget and cfg.get("max_position_pct"):
        caps.append(budget * float(cfg["max_position_pct"]) / 100.0 / (entry * unit))
    if cfg.get("max_order_usd"):
        caps.append(float(cfg["max_order_usd"]) / (entry * unit))
    if budget:
        caps.append(max(0.0, budget * (1 - float(cfg.get("cash_buffer_pct") or 0) / 100.0) - fee) / (entry * unit))
    if not caps:
        return 0
    if cfg.get("fractional"):
        return math.floor(min(caps) * 1e6 + 1e-6) / 1e6
    return int(min(caps) + 1e-9)


def detrend(pool):
    """The same days with the average daily move taken out: every ratio divided
    by exp(mean log close ratio), so the pool drifts neither up nor down."""
    m = statistics.mean(math.log(c) for _, _, _, c in pool)
    e = math.exp(m)
    return [(o / e, h / e, l / e, c / e) for o, h, l, c in pool]


def drift_of(pool):
    m = statistics.mean(math.log(c) for _, _, _, c in pool)
    return m


def simulate(pool, entry, stop, target, k, last, replays=10000, seed=19, window=2, side="buy"):
    """Monte Carlo replays of bars k+1..last. Same draws and order as the reel's sim.py."""
    long = side == "buy"
    risk = (entry - stop) if long else (stop - entry)
    r_target = round(((target - entry) if long else (entry - target)) / risk, 4)

    def slot(rng, i):
        return i if window == 0 else min(SESSION_BARS - 1, max(1, i + rng.randint(-window, window)))

    rng = random.Random(seed)
    choice = rng.choice
    outcomes, closes, paths = [], [], []
    for n in range(replays):
        p = entry
        outcome = None
        keep = n < SAMPLE_PATHS
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            hi, lo, cl = p * h, p * l, p * c
            if outcome is None:
                if long:
                    if lo <= stop:
                        outcome = "stop"        # both inside one bar: count the loss (conservative)
                    elif hi >= target:
                        outcome = "target"
                else:
                    if hi >= stop:
                        outcome = "stop"
                    elif lo <= target:
                        outcome = "target"
            p = cl
            if keep:
                path.append(round(p, 2))
        outcomes.append(outcome or "close")
        closes.append(p)
        if keep:
            paths.append(path)
    cnt = {x: outcomes.count(x) for x in ("target", "stop", "close")}
    green = sum(1 for o, p in zip(outcomes, closes)
                if o == "target" or (o == "close" and (p > entry if long else p < entry)))
    Rs = [r_target if o == "target" else -1.0 if o == "stop" else ((p - entry) if long else (entry - p)) / risk
          for o, p in zip(outcomes, closes)]
    srt = sorted(closes)
    # percentile bands per bar for the fan chart: a second run of 2,000 paths, same seed
    rng = random.Random(seed)
    choice = rng.choice
    allp = []
    for n in range(BAND_PATHS):
        p = entry
        path = [entry]
        for i in range(k + 1, last + 1):
            o, h, l, c = choice(pool[slot(rng, i)])
            p = p * c
            path.append(p)
        allp.append(path)
    bands = []
    for j in range(last - k + 1):
        col = sorted(pp[j] for pp in allp)
        bands.append([round(pct(col, q), 2) for q in BAND_Q])
    lo_, hi_ = pct(srt, 0.01), pct(srt, 0.99)
    W = (hi_ - lo_) / HIST_BINS
    bins = [0] * HIST_BINS
    for c in srt:
        b = int((c - lo_) / W) if W > 0 else 0
        if 0 <= b < HIST_BINS:
            bins[b] += 1
    return {
        "replays": replays, "seed": seed, "window": window, "bars_left": last - k,
        "p_target": round(cnt["target"] / replays, 4), "p_stop": round(cnt["stop"] / replays, 4),
        "p_neither": round(cnt["close"] / replays, 4), "p_green": round(green / replays, 4),
        "median_close": round(pct(srt, 0.5), 2), "p5_close": round(pct(srt, 0.05), 2),
        "p95_close": round(pct(srt, 0.95), 2), "avg_R": round(statistics.mean(Rs), 3),
        "r_at_target": r_target, "band_paths": BAND_PATHS, "bands": bands, "sample_paths": paths,
        "hist": {"lo": round(lo_, 2), "hi": round(hi_, 2), "bins": bins},
    }


# ---------------------------------------------------------------- stop rules and the history replay

def cents_away(x, long):
    """Round a stop to the cent, away from the entry: down for a buy, up for a sell."""
    c = round(x * 100, 4)
    return (math.floor(c) if long else math.ceil(c)) / 100.0


def opening_range(D, n):
    """(high, low) of the first n bars of a session given as {slot: bar} or a list."""
    rows = [D[i] for i in range(n)]
    return max(b["h"] for b in rows), min(b["l"] for b in rows)


def rule_stop(rule, oh, ol, entry, long):
    r = rule["stop_rule"]
    if r == "or_mid":
        return cents_away((oh + ol) / 2, long)
    if r in ("or_low", "or_high"):
        return cents_away(ol if long else oh, long)
    frac = rule["stop_pct"] / 100.0
    return cents_away(entry * (1 - frac) if long else entry * (1 + frac), long)


def history_replay(sessions, rule, last, side="buy"):
    """The plan's rule on every past full session: entry = the first bar after the
    opening range to close beyond it (up to the --until bar), then stop first, then
    target, bar by bar, else the close at --until."""
    long = side == "buy"
    n = rule["or_minutes"] // 5
    trades = []
    for d, D in sessions:
        oh, ol = opening_range(D, n)
        kk = next((i for i in range(n, last + 1) if (D[i]["c"] > oh if long else D[i]["c"] < ol)), None)
        if kk is None:
            continue
        e = round(D[kk]["c"], 2)
        s = rule_stop(rule, oh, ol, e, long)
        risk = (e - s) if long else (s - e)
        if risk <= 0:
            continue
        t = round(e + rule["target_r"] * risk, 2) if long else round(e - rule["target_r"] * risk, 2)
        oc = None
        for b in D[kk + 1:last + 1]:
            if (b["l"] <= s) if long else (b["h"] >= s):
                oc = "stop"
                break
            if (b["h"] >= t) if long else (b["l"] <= t):
                oc = "target"
                break
        cl = D[last]["c"]
        R = ((t - e) if long else (e - t)) / risk if oc == "target" else -1.0 if oc == "stop" else \
            ((cl - e) if long else (e - cl)) / risk
        trades.append({"date": d, "time": clock12(OPEN_MIN + 5 * (kk + 1)), "entry": e, "stop": s, "target": t,
                       "outcome": oc or "close", "R": round(R, 2)})
    return {
        "sessions": len(sessions), "triggered": len(trades),
        "target": sum(1 for x in trades if x["outcome"] == "target"),
        "stop": sum(1 for x in trades if x["outcome"] == "stop"),
        "close": sum(1 for x in trades if x["outcome"] == "close"),
        "green": sum(1 for x in trades if x["R"] > 0),
        "avg_R": round(statistics.mean(x["R"] for x in trades), 3) if trades else None,
        "rule": rule, "trades": trades,
    }


# ---------------------------------------------------------------- the plan

def _num(v, what):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise TMError("the plan needs a number for %s, got %r" % (what, v))
    if not x > 0 or math.isinf(x):
        raise TMError("the plan's %s must be a positive price, got %r" % (what, v))
    return x


def load_plan(a, now_utc):
    """The plan from --plan (trader/plan.json) or from the flags, checked and normalized."""
    if a.symbol:
        missing = [f for f in ("entry", "stop", "target", "entry_time") if getattr(a, f) is None]
        if missing:
            raise TMError("with --symbol also give %s" % ", ".join("--" + m.replace("_", "-") for m in missing))
        raw = {"symbol": a.symbol, "side": a.side, "date": a.date or to_eastern(now_utc).date().isoformat(),
               "entry": a.entry, "stop": a.stop, "target": a.target, "entry_time": a.entry_time,
               "setup": a.setup, "opening_range": {"minutes": a.or_minutes}, "stop_rule": a.stop_rule,
               "interval": "5m"}
        src = "flags"
    else:
        if not os.path.exists(a.plan):
            raise TMError("no plan at %s: run /trader-exit first, or pass --symbol --date --entry --stop "
                          "--target --entry-time" % a.plan)
        try:
            with open(a.plan, encoding="utf-8") as fh:
                raw = json.load(fh)
        except ValueError as e:
            raise TMError("%s is not valid JSON: %s" % (a.plan, e))
        if not isinstance(raw, dict):
            raise TMError("%s is not a plan" % a.plan)
        src = a.plan
    return normalize_plan(raw, src)


def normalize_plan(raw, src="flags"):
    """A plan dict (trader/plan.json shape) -> the checked plan the time machine runs."""
    sym = str(raw.get("symbol") or "").strip().upper()
    if not re.match(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$", sym):
        raise TMError("the plan needs a ticker symbol, got %r" % raw.get("symbol"))
    side = str(raw.get("side") or "buy").lower()
    if side not in ("buy", "sell"):
        raise TMError("side must be buy or sell, got %r" % raw.get("side"))
    interval = str(raw.get("interval") or "5m")
    if interval != "5m":
        raise TMError("5-minute bars only (the plan says %s): Yahoo keeps 60 days of 5-min bars but only about "
                      "7 days of 1-min bars, too few sessions for a fair replay pool" % interval)
    try:
        date = datetime.date.fromisoformat(str(raw.get("date") or "")).isoformat()
    except ValueError:
        raise TMError("the plan needs a date like 2026-10-19, got %r" % raw.get("date"))
    entry, stop, target = (_num(raw.get(k), k) for k in ("entry", "stop", "target"))
    long = side == "buy"
    if long and not stop < entry < target:
        raise TMError("a buy needs stop < entry < target (got stop %s, entry %s, target %s)" % (stop, entry, target))
    if not long and not target < entry < stop:
        raise TMError("a sell needs target < entry < stop (got target %s, entry %s, stop %s)" % (target, entry, stop))
    k = None
    if raw.get("entry_time"):
        close_min = parse_clock(raw["entry_time"], "entry_time")
        if (close_min - OPEN_MIN) % 5:
            raise TMError("entry_time %s is not on the 5-minute grid (use the bar's close, e.g. 10:15 AM)"
                          % raw["entry_time"])
        k = (close_min - OPEN_MIN) // 5 - 1
    if raw.get("entry_bar") is not None:
        try:
            kb = int(raw["entry_bar"])
        except (TypeError, ValueError):
            raise TMError("entry_bar must be a bar number, got %r" % raw["entry_bar"])
        if k is not None and kb != k:
            raise TMError("the plan disagrees with itself: entry_bar %d but entry_time %s is bar %d"
                          % (kb, raw["entry_time"], k))
        k = kb
    if k is None:
        raise TMError("the plan needs entry_time (the entry bar's close, e.g. 10:15 AM) or entry_bar")
    if not 0 <= k <= SESSION_BARS - 2:
        raise TMError("the entry must close between 9:35 AM and 3:55 PM to leave bars to replay "
                      "(got %s)" % clock12(OPEN_MIN + 5 * (k + 1)))
    orng = raw.get("opening_range") or {}
    or_min = orng.get("minutes", 15) if isinstance(orng, dict) else 15
    try:
        or_min = int(or_min)
    except (TypeError, ValueError):
        raise TMError("opening_range.minutes must be a number")
    if or_min < 5 or or_min % 5 or or_min >= 390:
        raise TMError("opening_range.minutes must be a multiple of 5 (got %s)" % or_min)
    risk = (entry - stop) if long else (stop - entry)
    return {
        "symbol": sym, "side": side, "date": date, "setup": str(raw.get("setup") or "orb"),
        "entry": entry, "entry_time": clock12(OPEN_MIN + 5 * (k + 1)), "entry_bar": k,
        "stop": stop, "target": target, "risk_per_share": round(risk, 2),
        "target_r": round(((target - entry) if long else (entry - target)) / risk, 2),
        "opening_range": dict(orng, minutes=or_min) if isinstance(orng, dict) else {"minutes": or_min},
        "stop_rule": str(raw.get("stop_rule") or "auto"), "interval": "5m",
        "flat_by": raw.get("flat_by"), "from": src,
    }


def resolve_rule(plan, entry_day):
    """The rule the history replay uses: orb, the plan's opening range, its stop rule
    (or_mid, or_low / or_high, or 'pct' = the plan's stop distance as a percent of
    the entry), and the plan's target R. 'auto' works the stop rule out from the
    plan day's own opening range. None when the setup is not orb."""
    if plan["setup"].lower() != "orb":
        return None
    long = plan["side"] == "buy"
    n = plan["opening_range"]["minutes"] // 5
    rule = {"setup": "orb", "or_minutes": plan["opening_range"]["minutes"], "stop_rule": plan["stop_rule"],
            "target_r": plan["target_r"],
            "stop_pct": round(100.0 * plan["risk_per_share"] / plan["entry"], 4)}
    far = "or_low" if long else "or_high"
    if rule["stop_rule"] == "auto":
        rule["stop_rule"] = "pct"
        if all(i in entry_day for i in range(n)):
            oh, ol = opening_range(entry_day, n)
            if abs(cents_away((oh + ol) / 2, long) - plan["stop"]) < 0.005:
                rule["stop_rule"] = "or_mid"
            elif abs(cents_away(ol if long else oh, long) - plan["stop"]) < 0.005:
                rule["stop_rule"] = far
    elif rule["stop_rule"] in ("or_low", "or_high") and rule["stop_rule"] != far:
        rule["stop_rule"] = "pct"
    elif rule["stop_rule"] not in ("or_mid", far):
        rule["stop_rule"] = "pct"
    if rule["stop_rule"] != "pct":
        del rule["stop_pct"]
    return rule


# ---------------------------------------------------------------- the run

def _until12(mc):
    t = mc.get("until") or "16:00"
    return clock12(int(t[:2]) * 60 + int(t[3:]))


def lean(mc):
    """(gap, share, break_even): the target's share of the replays that hit one side,
    minus the share that breaks even at the target's R. None when nothing hit a side."""
    pt, ps = mc["p_target"], mc["p_stop"]
    if pt + ps <= 0:
        return None
    r = mc.get("r_at_target") or 1.0
    share, even = pt / (pt + ps), 1.0 / (1.0 + r)
    return share - even, share, even


def verdict(mc):
    """One line from the numbers, see the docstring for the thresholds."""
    pt, ps = mc["p_target"], mc["p_stop"]
    lv = lean(mc)
    if lv is None:
        return "No replay reached the target or the stop by %s: the price at %s decides every one." % (
            _until12(mc), _until12(mc))
    d, share, even = lv
    r = mc.get("r_at_target") or 1.0
    one_r = abs(r - 1.0) < 0.005
    if abs(d) < COIN_FLIP:
        head = "Close to a coin flip" if one_r else "Close to break-even"
    elif abs(d) < STRONG:
        head = "Leans toward the target" if d > 0 else "Leans toward the stop"
    else:
        head = "Strongly toward the target" if d > 0 else "Strongly toward the stop"
    odds = "target first %.1f %% vs stop first %.1f %%" % (100 * pt, 100 * ps)
    if one_r:
        return "%s: %s." % (head, odds)
    return ("%s: at %gR the target has to come first in %.0f %% of the replays that hit one side; "
            "it did in %.0f %% (%s)." % (head, round(r, 2), 100 * even, 100 * share, odds))


def verdict_notes(mc):
    """The lines printed right below the verdict, so nothing reads as one-sided."""
    notes = []
    pn = mc.get("p_neither", 0)
    if pn > MANY_NEITHER and lean(mc) is not None:
        notes.append("%.1f %% of the replays hit neither by %s; the price at %s decides those."
                     % (100 * pn, _until12(mc), _until12(mc)))
    lv = lean(mc)
    avg = mc.get("avg_R")
    if lv and abs(lv[0]) >= COIN_FLIP and avg is not None and avg != 0 and (avg > 0) != (lv[0] > 0):
        notes.append("Average R is %+.3f all the same: the replays that hit neither pull it the other way." % avg)
    return notes


def intraday_costs(plan, mc, costs, fx, qty=None):
    """Fees and the account currency for a day trade (the rate barely moves inside a
    day, so today's rate is used). -> (info, warning)."""
    acct = str(costs.get("account_currency") or "EUR")
    fee = float(costs.get("fee_per_order") or 0)
    if acct == "USD":
        rate = 1.0
    elif fx is None:
        return None, "no %s rate: fees and the result in %s are left out (pass --fx RATE)" % (
            markets.fx_pair(acct, "USD"), acct)
    else:
        rate = float(fx)
    risk = plan["risk_per_share"]
    if qty is None:
        qty = trade_size(plan["entry"], risk, costs, rate)
    if qty <= 0:
        return None, "one share risks more than your max loss after fees: no size for the costs"
    fees_r = 2 * fee / (qty * risk * rate)
    avg = mc["avg_R"] * qty * risk * rate - 2 * fee
    return {"account_currency": acct, "fx": None if acct == "USD" else rate, "qty": _qty(qty),
            "fee_per_order": fee, "fees": round(2 * fee, 2), "fees_R": round(fees_r, 3),
            "avg_R_after_fees": round(mc["avg_R"] - fees_r, 3), "avg_after_fees": round(avg, 2),
            "position": round(qty * plan["entry"] * rate, 2)}, None


def detrend_slots(pool):
    """The 5-minute pool without its average bar-to-bar move (over every slot)."""
    flat = [x for slot in pool for x in slot]
    if not flat:
        return pool
    e = math.exp(statistics.mean(math.log(c) for _, _, _, c in flat))
    return [[(o / e, h / e, l / e, c / e) for o, h, l, c in slot] for slot in pool]


def time_machine(text, plan, now_utc, replays=10000, seed=19, window=2, until=None, source="yahoo",
                 costs=None, fx=None, qty=None):
    """Chart JSON text + a normalized plan -> the timemachine.json document.
    costs: the trader-budget config (account_currency, fee_per_order, limits)."""
    if not 1 <= replays <= 1000000:
        raise TMError("--replays must be between 1 and 1,000,000")
    if not 0 <= window <= 10:
        raise TMError("--window must be between 0 and 10 bars")
    sym = plan["symbol"]
    if markets.exchange_of(sym) != "NYSE":
        raise TMError("the intraday replay knows the NYSE session only (9:30 to 16:00 New York); for %s use "
                      "timemachine.py swing (daily bars, its own exchange's calendar)" % sym)
    result = chart_result(text, sym)
    meta, bars, dropped = parse_bars(result, now_utc)
    msym = str(meta.get("symbol") or "").upper()
    if msym and msym != markets.yahoo_symbol(sym):
        raise TMError("the data is for %s but the plan is for %s" % (msym, sym))
    gran = meta.get("dataGranularity")
    if gran and gran != "5m":
        raise TMError("the data has %s bars; the time machine needs 5-minute bars" % gran)
    if not bars:
        raise TMError("no complete 5-minute bars for %s in the data" % sym)
    k = plan["entry_bar"]
    early = plan["date"] in NYSE_EARLY_CLOSE
    end_min = EARLY_MIN if early else CLOSE_MIN
    until_min = end_min if until is None else parse_clock(until, "--until")
    if (until_min - OPEN_MIN) % 5 or until_min > end_min:
        raise TMError("--until must be on the 5-minute grid and no later than %s%s"
                      % (clock12(end_min), " (an early close)" if early else ""))
    last = (until_min - OPEN_MIN) // 5 - 1
    if last <= k:
        raise TMError("--until %s leaves nothing to replay after the %s entry" % (clock12(until_min),
                                                                             plan["entry_time"]))
    days = split_sessions(bars)
    entry_day = days.get(plan["date"], {})
    if k not in entry_day:
        reason = ("no bars for that day" if not entry_day else
                  "the data stops at the %s bar" % entry_day[max(entry_day)]["start"])
        raise TMError("the entry is not in the data: no complete %s bar (closing %s) on %s for %s (%s)"
                      % (clock24(OPEN_MIN + 5 * k), plan["entry_time"], plan["date"], sym, reason))
    eb = entry_day[k]
    warn = []
    if not eb["l"] - 0.01 <= plan["entry"] <= eb["h"] + 0.01:
        warn.append("the plan's entry %.2f is outside that bar's range %.2f to %.2f"
                    % (plan["entry"], eb["l"], eb["h"]))
    sessions, short = full_sessions(days, plan["date"])
    if len(sessions) < MIN_SESSIONS:
        raise TMError("only %d full session(s) of %s before %s in the data; the time machine needs at least %d"
                      % (len(sessions), sym, plan["date"], MIN_SESSIONS))
    pool = build_pool(sessions)
    mc = simulate(pool, plan["entry"], plan["stop"], plan["target"], k, last, replays, seed, window, plan["side"])
    mc = dict(mc, until=clock24(until_min), pool_sessions=len(sessions), pool_from=sessions[0][0],
              pool_to=sessions[-1][0],
              band_times=[clock24(OPEN_MIN + 5 * (j + 1)) for j in range(k, last + 1)])
    flat = simulate(detrend_slots(pool), plan["entry"], plan["stop"], plan["target"], k, last, replays, seed,
                    window, plan["side"])
    mc["no_trend"] = {kk: flat[kk] for kk in ("p_target", "p_stop", "p_neither", "p_green", "avg_R")}
    mc["trend_part_R"] = round(mc["avg_R"] - flat["avg_R"], 3)
    cinfo, cwarn = intraday_costs(plan, mc, dict(COST_DEFAULTS) if costs is None else costs, fx, qty)
    rule = resolve_rule(plan, entry_day)
    plan_out = {kk: v for kk, v in plan.items() if v is not None}
    if rule:
        plan_out["stop_rule"] = rule["stop_rule"]
        history = history_replay(sessions, rule, last, plan["side"])
    else:
        history = {"sessions": len(sessions), "triggered": 0, "rule": None, "trades": [],
                   "note": "skipped: the history replay knows the opening-range breakout (orb) only, "
                           "this plan's setup is %r" % plan["setup"]}
    last_bar = bars[-1]
    return {
        "created_by": "trader-timemachine",
        "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "data": {"symbol": msym or sym, "interval": "5m", "range": "60d",
                 "last_bar": "%s %s ET" % (last_bar["date"], last_bar["start"]),
                 "dropped": dropped, "short_sessions_left_out": short},
        "plan": plan_out,
        "mc": mc,
        "history": history,
        "verdict": verdict(mc),
        "verdict_notes": verdict_notes(mc),
        "costs": cinfo,
        "costs_note": cwarn,
        "warnings": warn,
        "note": ("A simulation built from %s's own last %d full sessions. It is not a prediction: earnings, "
                 "news and halts can do things those sessions never did. Same seed, same numbers." % (sym, len(sessions))),
    }


# ---------------------------------------------------------------- output

def pc(x):
    return "%.1f %%" % (100.0 * x)


def report(doc):
    p, m, h = doc["plan"], doc["mc"], doc["history"]
    long = p["side"] == "buy"
    until = clock12(int(m["until"][:2]) * 60 + int(m["until"][3:]))
    wd = WEEKDAYS[datetime.date.fromisoformat(p["date"]).weekday()]
    r = p["target_r"]
    lines = [
        "%s %s, %s %s: entry %.2f at %s (bar %d), stop %.2f, target %.2f (%sR, risk %.2f a share)."
        % (p["symbol"], p["side"], wd, p["date"], p["entry"], p["entry_time"], p["entry_bar"], p["stop"],
           p["target"], ("%g" % r), p["risk_per_share"]),
        "%s replays of the rest of the session, %s to %s (%d five-minute bars), seed %d."
        % ("{:,}".format(m["replays"]), p["entry_time"], until, m["bars_left"], m["seed"]),
        "Each bar is drawn whole from %s's own 5-min bars at the same time of day (+-%d bars) over its last "
        "%d full sessions (%s to %s)." % (p["symbol"], m["window"], m["pool_sessions"], m["pool_from"], m["pool_to"]),
        "",
        "  target first   %s" % pc(m["p_target"]),
        "  stop first     %s" % pc(m["p_stop"]),
        "  neither        %-8s still open at %s" % (pc(m["p_neither"]), until),
        "  green          %-8s target first, or %s the entry at %s" % (pc(m["p_green"]),
                                                                       "above" if long else "below", until),
        "",
        "  Price at %s: median %.2f, 90 %% of replays between %.2f and %.2f."
        % (until, m["median_close"], m["p5_close"], m["p95_close"]),
        "  Average R: %+.3f (R = the %.2f risk: %sR at the target, -1R at the stop)."
        % (m["avg_R"], p["risk_per_share"], ("+%g" % m["r_at_target"]), ),
    ]
    if m.get("no_trend"):
        nt = m["no_trend"]
        lines.append("  Without the past trend (same bars, average move taken out): target first %s, stop first %s, "
                     "average R %+.3f; the trend adds %+.3f." % (pc(nt["p_target"]), pc(nt["p_stop"]), nt["avg_R"],
                                                                 m["trend_part_R"]))
    ci = doc.get("costs")
    if ci:
        a = ci["account_currency"]
        lines.append("  Costs: %s share%s (%s), fees %s an order = %s a round trip = %.3fR. Average R after fees "
                     "%+.3f, about %s a trade%s." % (
                         fmt_qty(ci["qty"]), "" if ci["qty"] == 1 else "s", markets.money(ci["position"], a),
                         markets.money(ci["fee_per_order"], a),
                         markets.money(ci["fees"], a), ci["fees_R"], ci["avg_R_after_fees"],
                         markets.money(ci["avg_after_fees"], a),
                         (" at %.4f %s per 1 USD" % (ci["fx"], a)) if ci.get("fx") else ""))
    lines.append("")
    if h.get("rule"):
        ru = h["rule"]
        stop_words = {"or_mid": "opening-range midpoint", "or_low": "opening-range low",
                      "or_high": "opening-range high"}.get(ru["stop_rule"],
                                                           "%.2f %% from the entry" % ru.get("stop_pct", 0))
        if h["triggered"]:
            lines.append("History: the same rule (%d-min opening range, stop at the %s, %gR target) on each of "
                         "those %d real sessions fired %d times: %d target, %d stop, %d neither. Average R %+.3f."
                         % (ru["or_minutes"], stop_words, ru["target_r"], h["sessions"], h["triggered"],
                            h["target"], h["stop"], h["close"], h["avg_R"]))
        else:
            lines.append("History: the same rule never fired in those %d sessions." % h["sessions"])
    else:
        lines.append("History: " + h.get("note", "skipped."))
    lines += ["", doc["verdict"]] + list(doc.get("verdict_notes") or []) + [""]
    for w in (doc.get("warnings") or []) + ([doc["costs_note"]] if doc.get("costs_note") else []):
        lines.append("Note: " + w + ".")
    if doc["data"]["short_sessions_left_out"]:
        lines.append("Left out %d short session(s) (half days or gaps): %s."
                     % (len(doc["data"]["short_sessions_left_out"]),
                        ", ".join(x["date"] for x in doc["data"]["short_sessions_left_out"])))
    lines.append(doc["note"] + " Repeat this run with --seed %d." % m["seed"])
    return lines


def render_chart(doc, height=17):
    """ASCII fan chart of the bands: one column per 5-min bar."""
    p, m = doc["plan"], doc["mc"]
    bands, times = m["bands"], m["band_times"]
    lo = min([b[0] for b in bands] + [p["stop"], p["target"]])
    hi = max([b[4] for b in bands] + [p["stop"], p["target"]])
    pad = (hi - lo) * 0.04 or 0.01
    lo, hi = lo - pad, hi + pad
    step = (hi - lo) / (height - 1)

    def row(price):
        return max(0, min(height - 1, int(round((hi - price) / step))))
    grid = [[" "] * len(bands) for _ in range(height)]
    for j, b in enumerate(bands):
        r5, r25, r50, r75, r95 = [row(x) for x in b]
        for r in range(r95, r5 + 1):
            grid[r][j] = "."
        for r in range(r75, r25 + 1):
            grid[r][j] = ":"
        grid[r50][j] = "*"
    marks = {row(p["target"]): "target", row(p["stop"]): "stop"}
    if row(p["entry"]) not in marks:
        marks[row(p["entry"])] = "entry"
    for r in (row(p["target"]), row(p["stop"])):
        grid[r] = ["-" if ch == " " else ch for ch in grid[r]]
    out = ["%s %s, %s replay paths from the %s entry (seed %d)" % (
        p["symbol"], p["date"], "{:,}".format(m.get("band_paths", BAND_PATHS)), p["entry_time"], m["seed"])]
    for r in range(height):
        label = marks.get(r)
        price = {"target": p["target"], "stop": p["stop"], "entry": p["entry"]}.get(label, hi - r * step)
        left = ("%9.2f |" % price) if (label or r in (0, height - 1)) else "          |"
        out.append(left + "".join(grid[r]) + ("  " + label if label else ""))
    axis = [" "] * len(bands)
    for j in sorted({0, len(bands) // 2, len(bands) - 1}):
        t = times[j]
        hh, mm = int(t[:2]), t[3:]
        lab = "%d:%s" % (hh % 12 or 12, mm)
        s = max(0, min(j, len(bands) - len(lab)))
        axis[s:s + len(lab)] = list(lab)
    out.append("          +" + "-" * len(bands))
    out.append("           " + "".join(axis))
    out.append("* median   : middle half of the paths   . 90 % of the paths   - stop and target")
    return out


# ---------------------------------------------------------------- swing replays (daily bars, days to weeks)

SWING_DAYS = (5, 10, 15)       # one, two and three weeks of trading days
SWING_RANGES = ("2y", "5y", "10y")
SWING_MIN_BARS = 400           # about 1.6 years of daily bars after holidays: below that, refuse
VIX_SYMBOL = "^VIX"
VIX_CLAMP = (0.6, 1.8)         # the volatility scale never goes beyond these
EXPLORE_REPLAYS = 2000
EXPLORE_STOPS = (0.75, 1.0, 1.5)
EXPLORE_TARGETS = (1.0, 1.5, 2.0, 3.0)
SEC_UA_ENV = "SEC_USER_AGENT"


def daily_url(sym, host="query2", rng="2y"):
    return "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=%s&interval=1d" % (
        host, urllib.parse.quote(markets.yahoo_symbol(sym)), rng)


def fetch_daily(sym, rng="2y"):
    return fetch_chart(sym, lambda s_, h: daily_url(s_, h, rng))


def read_offline_daily(path, sym, rng="2y"):
    """A folder holding <SYM>-<range>1d.json(.gz) (^VIX too), or one file."""
    if os.path.isdir(path):
        for name in ("%s-%s1d.json" % (sym.upper(), rng), "%s-%s1d.json.gz" % (sym.upper(), rng)):
            if os.path.exists(os.path.join(path, name)):
                path = os.path.join(path, name)
                break
        else:
            raise TMError("no %s-%s1d.json(.gz) in %s" % (sym.upper(), rng, path))
    return read_offline(path, sym)


def parse_daily(result, ex, now_utc):
    """Yahoo daily chart result -> (meta, bars). One bar per local trading date,
    oldest first. Today's bar is left out while the exchange has not closed yet:
    a bar that is still moving is not a finished day."""
    meta = result.get("meta") or {}
    stamps = result.get("timestamp") or []
    q = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
    cols = [q.get(k) or [] for k in ("open", "high", "low", "close", "volume")]
    st = markets.market_status(ex, now_utc)
    today = st["date"]
    unfinished = st["open"] or st["reason"] in ("before the open",) or "lunch" in st["reason"]
    bars = {}
    for i, ts in enumerate(stamps):
        o, h, l, c, v = [col[i] if i < len(col) else None for col in cols]
        if ts is None or None in (o, h, l, c) or not (o > 0 and h > 0 and l > 0 and c > 0):
            continue
        d = markets.to_local(ex, utc_of(ts)).date().isoformat()
        if d > today or (d == today and unfinished):
            continue
        bars[d] = {"date": d, "o": o, "h": max(h, o, c), "l": min(l, o, c), "c": c, "v": v or 0}
    return meta, [bars[d] for d in sorted(bars)]


def build_daily_pool(bars):
    """Every day as (open, high, low, close) / the previous day's close."""
    return [(b["o"] / a["c"], b["h"] / a["c"], b["l"] / a["c"], b["c"] / a["c"])
            for a, b in zip(bars, bars[1:])]


def daily_atr(bars, n=14):
    """Average true range of the last n days."""
    trs = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"])) for a, b in zip(bars, bars[1:])]
    return statistics.mean(trs[-n:]) if trs else None


def vix_scale(vix_bars, since=None):
    """The VIX now against its average since `since` (the pool's first date):
    scale = now / average, kept between 0.6 and 1.8."""
    rows = [b for b in vix_bars if not since or b["date"] >= since]
    if not rows:
        return None
    avg = statistics.mean(b["c"] for b in rows)
    now = rows[-1]["c"]
    raw = now / avg
    return {"symbol": VIX_SYMBOL, "now": round(now, 2), "as_of": rows[-1]["date"], "average": round(avg, 2),
            "since": rows[0]["date"], "raw": round(raw, 3),
            "scale": round(min(VIX_CLAMP[1], max(VIX_CLAMP[0], raw)), 3)}


def scale_pool(pool, scale):
    """Stretch every day's move around the average daily drift: log(x) -> m + scale * (log(x) - m).
    scale 1.2 = 20 % bigger swings, same drift; the order of open, high, low, close is kept."""
    if abs(scale - 1.0) < 1e-9:
        return pool
    m = statistics.mean(math.log(c) for _, _, _, c in pool)
    f = lambda x: math.exp(m + scale * (math.log(x) - m))  # noqa: E731
    return [(f(o), f(h), f(l), f(c)) for o, h, l, c in pool]


def simulate_swing(pool, entry, stop, target, horizons=SWING_DAYS, replays=10000, seed=19, fx_pool=None,
                   cost=None):
    """Monte Carlo of whole trading days drawn from the stock's own history.
    Each day: a gap through the stop or the target fills at the open (worse or
    better than planned); inside the day the stop is checked before the target
    (a day that touches both counts as the stop). The path goes on after an exit
    so the price at each horizon is the stock's, not the trade's.

    fx_pool  the exchange rate's move on the same days (same index as pool):
             the account-currency result moves with it
    cost     {"qty", "unit", "fees"}: shares, account currency per 1 unit of the
             price today, fees per round trip; adds an "account" block per horizon"""
    hs = sorted(set(int(h) for h in horizons))
    H = hs[-1]
    risk = entry - stop
    r_t = (target - entry) / risk
    rng = random.Random(seed)
    pick = rng.randrange          # the same draws as rng.choice(pool)
    n = len(pool)
    acc = {h: {"target": 0, "stop": 0, "open": 0, "R": [], "closes": [], "net": [], "net0": []} for h in hs}
    hset = set(hs)
    if cost:
        qty, unit, fees = cost["qty"], cost["unit"], cost["fees"]
    for _ in range(replays):
        p = entry
        f = 1.0
        hit = fill = hit_day = None
        f_hit = 1.0
        for day in range(1, H + 1):
            k = pick(n)
            o, hi, lo, c = pool[k]
            if fx_pool is not None:
                f *= fx_pool[k]
            op, hp, lp, cp = p * o, p * hi, p * lo, p * c
            if hit is None:
                if op <= stop:
                    hit, fill = "stop", op
                elif op >= target:
                    hit, fill = "target", op
                elif lp <= stop:
                    hit, fill = "stop", stop
                elif hp >= target:
                    hit, fill = "target", target
                if hit:
                    hit_day = day
                    f_hit = f
            p = cp
            if day in hset:
                a = acc[day]
                if hit and hit_day <= day:
                    a[hit] += 1
                    a["R"].append((fill - entry) / risk)
                    px, fx_ = fill, f_hit
                else:
                    a["open"] += 1
                    a["R"].append((p - entry) / risk)
                    px, fx_ = p, f
                a["closes"].append(p)
                if cost:
                    a["net"].append(qty * unit * (px * fx_ - entry) - fees)
                    a["net0"].append(qty * unit * (px - entry) - fees)
    out = {}
    for h in hs:
        a = acc[h]
        srt = sorted(a["closes"])
        Rs = a["R"]
        out[h] = {
            "days": h, "p_target": round(a["target"] / replays, 4), "p_stop": round(a["stop"] / replays, 4),
            "p_neither": round(a["open"] / replays, 4), "p_green": round(sum(1 for r in Rs if r > 0) / replays, 4),
            "avg_R": round(statistics.mean(Rs), 3), "avg_pnl_per_share": round(statistics.mean(Rs) * risk, 4),
            "median_close": round(pct(srt, 0.5), 4), "p5_close": round(pct(srt, 0.05), 4),
            "p25_close": round(pct(srt, 0.25), 4), "p75_close": round(pct(srt, 0.75), 4),
            "p95_close": round(pct(srt, 0.95), 4), "r_at_target": round(r_t, 4),
        }
        if cost and qty > 0:
            net = sorted(a["net"])
            avg = statistics.mean(net)
            avg0 = statistics.mean(a["net0"])
            max_loss = qty * unit * risk + fees
            out[h]["account"] = {
                "avg": round(avg, 2), "avg_without_fx": round(avg0, 2), "fx_part": round(avg - avg0, 2),
                "fees": round(fees, 2), "p_green": round(sum(1 for x in net if x > 0) / replays, 4),
                "avg_R": round(avg / max_loss, 3), "p5": round(pct(net, 0.05), 2), "p95": round(pct(net, 0.95), 2)}
    return out


def swing_lean(h):
    """Like lean(): the target's share of the runs that hit a side against break-even 1 / (1 + R)."""
    return lean({"p_target": h["p_target"], "p_stop": h["p_stop"], "r_at_target": h["r_at_target"]})


SWING_EDGE = 0.05     # |average R| under this: a coin flip
SWING_STRONG = 0.20   # at or over this: favourable / unfavourable


def swing_verdict(h):
    """A few words for a holding period, from the average R (what a trade earns
    on average, in units of the risk): under 0.05R either way is a coin flip,
    0.05 to 0.2 a slight edge or drag, 0.2 or more favourable or unfavourable."""
    avg = h["avg_R"]
    if abs(avg) < SWING_EDGE:
        return "coin flip"
    if avg >= SWING_STRONG:
        return "favourable"
    if avg > 0:
        return "slight edge"
    if avg <= -SWING_STRONG:
        return "unfavourable"
    return "slight drag"


def explore_swing(pool, entry, risk, horizons=SWING_DAYS, replays=EXPLORE_REPLAYS, seed=19):
    """Other stops (0.75x, 1x, 1.5x the plan's distance) and targets (1R to 3R)
    on the same pool, every horizon, fewer runs. Sorted by average profit per
    share (R alone would favour tight stops)."""
    rows = []
    for sm in EXPLORE_STOPS:
        st = entry - risk * sm
        if st <= 0:
            continue
        for tr in EXPLORE_TARGETS:
            tg = entry + tr * risk * sm
            res = simulate_swing(pool, entry, st, tg, horizons, replays, seed)
            for h, r in res.items():
                rows.append({"stop": round(st, 4), "target": round(tg, 4), "stop_x": sm, "target_r": tr, "days": h,
                             "p_target": r["p_target"], "p_stop": r["p_stop"], "avg_R": r["avg_R"],
                             "avg_pnl_per_share": r["avg_pnl_per_share"]})
    rows.sort(key=lambda x: -x["avg_pnl_per_share"])
    return rows


def _parse_level(text, entry, risk=None, what="--stop"):
    """'220', 'pct:5' (5 % under / over the entry), or for a target '2R'."""
    t = str(text).strip().lower()
    try:
        if t.startswith("pct:"):
            x = float(t[4:])
            return entry * (1 - x / 100.0) if what == "--stop" else entry * (1 + x / 100.0)
        if t.endswith("r") and what == "--target":
            if risk is None:
                raise TMError("a target in R needs a stop first")
            return entry + float(t[:-1]) * risk
        return float(t)
    except ValueError:
        raise TMError("%s wants a price, pct:X%s, not %r" % (what, " or 2R" if what == "--target" else "", text))


def load_swing_plan(a, now_utc):
    """A swing plan from the flags or a trader-exit plan with hold_days."""
    if a.symbol:
        raw = {"symbol": a.symbol, "entry": a.entry, "stop": a.stop, "target": a.target, "date": a.date,
               "hold_days": None, "from": "flags"}
    else:
        if not os.path.exists(a.plan):
            raise TMError("no plan at %s: run trader-exit plan --hold-days N, or pass --symbol --stop --target"
                          % a.plan)
        try:
            with open(a.plan, encoding="utf-8") as fh:
                raw = json.load(fh)
        except ValueError as e:
            raise TMError("%s is not valid JSON: %s" % (a.plan, e))
        if not isinstance(raw, dict):
            raise TMError("%s is not a plan" % a.plan)
        raw = dict(raw, **{"from": a.plan})
        for k in ("entry", "stop", "target"):
            if getattr(a, k, None) is not None:
                raw[k] = getattr(a, k)
    sym = str(raw.get("symbol") or "").strip().upper()
    if not re.match(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$", sym):
        raise TMError("the plan needs a ticker symbol, got %r" % raw.get("symbol"))
    if str(raw.get("side") or "buy").lower() not in ("buy", "long"):
        raise TMError("swing replays plan longs only")
    ex = markets.exchange_of(sym)
    if ex is None:
        raise TMError("%s: that exchange suffix is not supported (NYSE/Nasdaq, .DE, .PA, .AS, .L, .T)" % sym)
    if raw.get("stop") is None or raw.get("target") is None:
        raise TMError("a swing replay needs a stop and a target (--stop 220 or pct:5, --target 250 or 2R)")
    return {"symbol": sym, "exchange": ex, "currency": markets.EXCHANGES[ex]["currency"], "raw": raw,
            "hold_days": raw.get("hold_days"), "date": raw.get("date")}


def sec_earnings_dates(sym, ua, getter=None):
    """Dates of the company's earnings 8-Ks (item 2.02) on SEC EDGAR, oldest first.
    US listings only; needs SEC_USER_AGENT ("Name email")."""
    get = getter or (lambda url: _get_ua(url, ua))
    tick = json.loads(get("https://www.sec.gov/files/company_tickers.json"))
    cik = None
    want = sym.upper().replace(".", "-")
    for row in (tick.values() if isinstance(tick, dict) else tick):
        if str(row.get("ticker", "")).upper() in (sym.upper(), want):
            cik = int(row["cik_str"])
            break
    if cik is None:
        raise TMError("SEC EDGAR does not list %s" % sym)
    sub = json.loads(get("https://data.sec.gov/submissions/CIK%010d.json" % cik))
    rec = (sub.get("filings") or {}).get("recent") or {}
    forms, dates, items = rec.get("form", []), rec.get("filingDate", []), rec.get("items", [])
    out = sorted({d for f, d, it in zip(forms, dates, items) if f == "8-K" and "2.02" in str(it)})
    return out


def _get_ua(url, ua):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        raise TMError("could not read %s: %s" % (url, getattr(e, "reason", e)))


def estimate_next_earnings(dates, after):
    """The next earnings date from the last ones: last + the median gap (about
    a quarter), stepped forward until it is after `after`."""
    if len(dates) < 2:
        return None
    ds = [datetime.date.fromisoformat(d) for d in dates[-5:]]
    gap = statistics.median((b - a).days for a, b in zip(ds, ds[1:]))
    if not 70 <= gap <= 120:
        gap = 91
    nxt = ds[-1] + datetime.timedelta(days=int(gap))
    while nxt <= after:
        nxt += datetime.timedelta(days=int(gap))
    return {"date": nxt.isoformat(), "estimated": True,
            "basis": "last earnings 8-K on %s + %d days (the median gap)" % (ds[-1].isoformat(), gap)}


def earnings_info(sym, ex, given, path, start, offline=False):
    """The next earnings date: --earnings, the plan, trader/earnings.json, or for a
    US ticker an estimate from its SEC filings. None when nothing knows."""
    if given:
        return {"date": str(given), "estimated": False, "basis": "given"}
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except ValueError as e:
            raise TMError("%s is not valid JSON: %s" % (path, e))
        v = doc.get(sym) if isinstance(doc, dict) else None
        if isinstance(v, list):
            v = next((x for x in sorted(v) if x > start.isoformat()), None)
        if v:
            return {"date": str(v), "estimated": False, "basis": path}
    if ex == "NYSE" and not offline and os.environ.get(SEC_UA_ENV):
        try:
            return estimate_next_earnings(sec_earnings_dates(sym, os.environ[SEC_UA_ENV]), start)
        except (TMError, ValueError, KeyError):
            return None
    return None


def fx_pool_for(bars, history):
    """The exchange rate's day-over-day move on each pool day (same order as
    build_daily_pool), from [(date, rate)]; a missing date keeps the last rate."""
    import bisect
    if not history:
        return None
    dates = [d for d, _ in history]
    rates = [r for _, r in history]

    def rate(d):
        i = bisect.bisect_right(dates, d) - 1
        return rates[max(i, 0)]
    return [rate(b["date"]) / rate(a["date"]) for a, b in zip(bars, bars[1:])]


def swing_costs(entry, risk, cur, costs, fx=None, qty=None):
    """-> (cost dict for simulate_swing, info for the report) or (None, warning)."""
    acct = str(costs.get("account_currency") or "EUR")
    fee = float(costs.get("fee_per_order") or 0)
    same = acct == ("GBP" if cur == "GBp" else cur)
    if same:
        rate = 1.0
    elif fx is None:
        return None, "no %s exchange rate: the results in %s and the fees are left out (pass --fx RATE)" % (
            markets.fx_pair(acct, cur), acct)
    else:
        rate = float(fx)
    unit = rate / (100.0 if cur == "GBp" else 1.0)
    if qty is None:
        qty = trade_size(entry, risk, costs, unit)
    info = {"account_currency": acct, "fx": None if same else rate, "pair": None if same else markets.fx_pair(acct, cur),
            "qty": _qty(qty), "fee_per_order": fee, "fees": round(2 * fee, 2),
            "position": round(qty * entry * unit, 2), "max_loss": round(qty * risk * unit + 2 * fee, 2),
            "sized": "given" if costs.get("_qty_given") else "like trader-budget (max loss %s, budget %s)" % (
                markets.money(float(costs.get("max_loss_per_trade_usd") or 0), acct),
                markets.money(float(costs.get("budget") or 0), acct))}
    if qty <= 0:
        return None, "one share risks more than your max loss after fees: no size for the results in %s" % acct
    return {"qty": float(qty), "unit": unit, "fees": 2 * fee}, info


def swing_machine(text, plan, now_utc, horizons=SWING_DAYS, replays=10000, seed=19, vix_text=None,
                  vix_mode="auto", earnings=None, macro=None, explore=False, source="yahoo", rng="2y",
                  fx_text=None, costs=None, fx=None, qty=None):
    """Daily chart JSON + a swing plan -> the timemachine-swing.json document.
    fx_text: the Yahoo chart of the pair (EURUSD=X); costs: the trader-budget config
    (account_currency, fee_per_order, sizing limits); fx/qty pin the rate / the size."""
    if not 1 <= replays <= 1000000:
        raise TMError("--replays must be between 1 and 1,000,000")
    hs = sorted(set(int(h) for h in horizons))
    if not hs or hs[0] < 1 or hs[-1] > 60:
        raise TMError("--days wants trading days between 1 and 60, e.g. 5,10,15")
    sym, ex = plan["symbol"], plan["exchange"]
    result = chart_result(text, sym)
    meta, bars = parse_daily(result, ex, now_utc)
    msym = str(meta.get("symbol") or "").upper()
    if msym and msym != markets.yahoo_symbol(sym):
        raise TMError("the data is for %s but the plan is for %s" % (msym, sym))
    if meta.get("dataGranularity") and meta["dataGranularity"] != "1d":
        raise TMError("the data has %s bars; the swing replay needs daily bars" % meta["dataGranularity"])
    if len(bars) < SWING_MIN_BARS:
        raise TMError("only %d daily bars of %s in the data; the swing replay needs at least %d (about two years)"
                      % (len(bars), sym, SWING_MIN_BARS))
    etf = str(meta.get("instrumentType") or "").upper() == "ETF"
    if etf:
        earnings = None          # a fund has no earnings dates of its own
    raw = plan["raw"]
    last = bars[-1]
    live = meta.get("regularMarketPrice")
    live_t = meta.get("regularMarketTime")
    if raw.get("entry") is not None:
        entry, entry_from = float(raw["entry"]), "plan"
    elif isinstance(live, (int, float)) and live > 0 and isinstance(live_t, (int, float)) and \
            markets.to_local(ex, utc_of(live_t)).date().isoformat() > last["date"]:
        entry = float(live)
        entry_from = "latest price %s" % markets.to_local(ex, utc_of(live_t)).strftime("%Y-%m-%d %H:%M")
    else:
        entry, entry_from = last["c"], "last close %s" % last["date"]
    stop = _parse_level(raw["stop"], entry)
    if not 0 < stop < entry:
        raise TMError("a long's stop goes under the entry (entry %.4g, stop %.4g)" % (entry, stop))
    risk = entry - stop
    target = _parse_level(raw["target"], entry, risk, "--target")
    if not target > entry:
        raise TMError("a long's target goes above the entry (entry %.4g, target %.4g)" % (entry, target))
    pool = build_daily_pool(bars)
    vol = None
    warnings = []
    if vix_mode not in ("off", "auto"):
        try:
            v = float(vix_mode)
        except ValueError:
            raise TMError("--vix wants auto, off or a number like 18.5")
        vix_bars = parse_daily(chart_result(vix_text, VIX_SYMBOL), "NYSE", now_utc)[1] if vix_text else []
        avg = statistics.mean(b["c"] for b in vix_bars if b["date"] >= bars[0]["date"]) if vix_bars else None
        if not avg:
            raise TMError("--vix %s needs the VIX history for its average (leave --vix auto)" % vix_mode)
        vol = {"symbol": VIX_SYMBOL, "now": v, "as_of": "given", "average": round(avg, 2), "since": bars[0]["date"],
               "raw": round(v / avg, 3), "scale": round(min(VIX_CLAMP[1], max(VIX_CLAMP[0], v / avg)), 3)}
    elif vix_mode == "auto":
        if vix_text:
            vol = vix_scale(parse_daily(chart_result(vix_text, VIX_SYMBOL), "NYSE", now_utc)[1], bars[0]["date"])
        if vol is None:
            warnings.append("no VIX data: the replays use the stock's own swings unscaled")
    scale = vol["scale"] if vol else 1.0
    sim_pool = scale_pool(pool, scale)
    cur = meta.get("currency") or plan["currency"]
    costs = dict(COST_DEFAULTS) if costs is None else costs
    acct = str(costs.get("account_currency") or "EUR")
    fx_hist, fx_live = None, fx
    if acct != ("GBP" if cur == "GBp" else cur) and fx_text:
        try:
            q = markets.parse_fx(fx_text, markets.fx_pair(acct, cur), cur)
            fx_hist = q["history"]
            if fx_live is None:
                fx_live = q["rate"]
        except markets.FXError as e:
            warnings.append(str(e))
    cost, cost_info = swing_costs(entry, risk, cur, costs, fx_live, qty)
    if cost is None:
        warnings.append(cost_info)
        cost_info = None
    fxp = fx_pool_for(bars, fx_hist) if (cost and fx_hist) else None
    if cost and cost_info.get("fx") and fxp is None:
        warnings.append("no exchange-rate history: the results in %s use today's rate throughout" % acct)
    res = simulate_swing(sim_pool, entry, stop, target, hs, replays, seed, fxp, cost)
    flat = simulate_swing(scale_pool(detrend(pool), scale), entry, stop, target, hs, replays, seed, fxp, cost)
    m = drift_of(pool)
    start = datetime.date.fromisoformat(plan["date"]) if plan.get("date") else \
        datetime.date.fromisoformat(markets.market_status(ex, now_utc)["date"])
    rows = []
    for h in hs:
        r = dict(res[h])
        r["exit_by"] = markets.add_trading_days(ex, start, h).isoformat()
        f = flat[h]
        r["no_trend"] = {k: f[k] for k in ("p_target", "p_stop", "p_green", "avg_R")}
        if f.get("account"):
            r["no_trend"]["account_avg"] = f["account"]["avg"]
            r["no_trend"]["account_avg_R"] = f["account"]["avg_R"]
        r["trend_part_R"] = round(r["avg_R"] - f["avg_R"], 3)
        # the verdict counts what lands in your account: after fees and the exchange rate
        r["verdict"] = swing_verdict({"avg_R": r["account"]["avg_R"]} if r.get("account") else r)
        r["verdict_no_trend"] = swing_verdict({"avg_R": f["account"]["avg_R"]} if f.get("account") else f)
        r["earnings_inside"] = bool(earnings and start.isoformat() < earnings["date"] <= r["exit_by"])
        r["macro_inside"] = [e for e in (macro or []) if start.isoformat() < str(e["date"]) <= r["exit_by"]]
        rows.append(r)
    best = max(rows, key=lambda r: r["account"]["avg_R"] if r.get("account") else r["avg_R"])
    atr = daily_atr(bars)
    doc = {
        "created_by": "trader-timemachine", "mode": "swing",
        "created_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "source": source,
        "data": {"symbol": msym or sym, "interval": "1d", "range": rng, "bars": len(bars), "from": bars[0]["date"],
                 "to": last["date"], "last_close": round(last["c"], 4), "currency": meta.get("currency") or plan["currency"],
                 "exchange": ex, "atr14": round(atr, 4) if atr else None,
                 "instrument": "ETF" if etf else (meta.get("instrumentType") or None)},
        "plan": {"symbol": sym, "side": "buy", "entry": round(entry, 4), "stop": round(stop, 4),
                 "target": round(target, 4), "risk_per_share": round(risk, 4), "target_r": round((target - entry) / risk, 3),
                 "entry_from": entry_from,
                 "start": start.isoformat(), "hold_days": plan.get("hold_days"), "from": raw.get("from")},
        "replays": replays, "seed": seed, "volatility": vol, "vol_scale": scale,
        "costs": cost_info,
        "trend": {"daily_pct": round(100 * (math.exp(m) - 1), 4), "yearly_pct": round(100 * (math.exp(252 * m) - 1), 1),
                  "note": "the pool's average daily move; the no-trend replays take it out"},
        "horizons": rows, "best_days": best["days"],
        "earnings": earnings, "macro": macro or [],
        "warnings": warnings,
        "note": ("Built from %s's own %d trading days (%s to %s), each drawn whole and at random. Not a prediction: "
                 "earnings, news and shocks can do what those days never did; streaks of calm or panic are "
                 "not kept. Same seed, same numbers." % (sym, len(bars), bars[0]["date"], last["date"])),
    }
    if atr:
        doc["plan"]["stop_atr"] = round(risk / atr, 2)
    if earnings is None and not etf:
        warnings.append("next earnings date unknown: pass --earnings YYYY-MM-DD or add it to trader/earnings.json"
                        + ("" if ex == "NYSE" else " (no free source for non-US listings here)"))
    if explore:
        doc["explore"] = explore_swing(sim_pool, entry, risk, hs, EXPLORE_REPLAYS, seed)[:5]
    return doc


def _m(x, cur):
    return markets.money(x, cur)


def swing_report(doc):
    p, d = doc["plan"], doc["data"]
    cur = d["currency"]
    rows = doc["horizons"]
    lines = ["%s swing (long) on %s: entry %s (%s), stop %s, target %s (%gR, risk %s a share, %.1f %% of the entry)."
             % (p["symbol"], markets.EXCHANGES[d["exchange"]]["name"], _m(p["entry"], cur), p["entry_from"],
                _m(p["stop"], cur), _m(p["target"], cur), p["target_r"], _m(p["risk_per_share"], cur),
                100.0 * p["risk_per_share"] / p["entry"])]
    if d.get("atr14"):
        lines.append("Average daily range (ATR 14) %s: the stop is %.2f ATRs away%s." % (
            _m(d["atr14"], cur), p.get("stop_atr", 0),
            " (inside one normal day's swing: easy to get shaken out)" if p.get("stop_atr", 9) < 1 else ""))
    lines.append("%s replays per holding period, days drawn from %d trading days (%s to %s), seed %d."
                 % ("{:,}".format(doc["replays"]), d["bars"], d["from"], d["to"], doc["seed"]))
    v = doc.get("volatility")
    if v:
        lines.append("VIX %.2f (%s) vs its average %.2f since %s: swings scaled x%.2f%s." % (
            v["now"], v["as_of"], v["average"], v["since"], v["scale"],
            "" if abs(v["raw"] - v["scale"]) < 0.001 else " (capped from x%.2f)" % v["raw"]))
    lines.append("")
    w = 14
    lines.append("%-22s" % "" + "".join(("%d days" % r["days"]).rjust(w) for r in rows))
    lines.append("%-22s" % "exit by" + "".join(r["exit_by"].rjust(w) for r in rows))
    for label, key in (("target first", "p_target"), ("stop first", "p_stop"), ("neither (still open)", "p_neither"),
                       ("in profit", "p_green")):
        lines.append("%-22s" % label + "".join(pc(r[key]).rjust(w) for r in rows))
    lines.append("%-22s" % "average R" + "".join(("%+.3f" % r["avg_R"]).rjust(w) for r in rows))
    lines.append("%-22s" % "avg P/L a share" + "".join(("%+.2f" % r["avg_pnl_per_share"]).rjust(w) for r in rows))
    lines.append("%-22s" % "price: 5 %" + "".join(_m(r["p5_close"], cur).rjust(w) for r in rows))
    lines.append("%-22s" % "price: median" + "".join(_m(r["median_close"], cur).rjust(w) for r in rows))
    lines.append("%-22s" % "price: 95 %" + "".join(_m(r["p95_close"], cur).rjust(w) for r in rows))
    lines.append("%-22s" % "without trend: avg R" + "".join(("%+.3f" % r["no_trend"]["avg_R"]).rjust(w) for r in rows))
    lines.append("%-22s" % "  trend's part" + "".join(("%+.3f" % r["trend_part_R"]).rjust(w) for r in rows))
    ci = doc.get("costs")
    if ci:
        a = ci["account_currency"]
        lines.append("%-22s" % ("in %s after fees" % a) + "".join(_m(r["account"]["avg"], a).rjust(w) for r in rows))
        if ci.get("fx"):
            lines.append("%-22s" % "  of that FX" + "".join(_m(r["account"]["fx_part"], a).rjust(w) for r in rows))
        lines.append("%-22s" % "  in profit" + "".join(pc(r["account"]["p_green"]).rjust(w) for r in rows))
        lines.append("%-22s" % "  avg R after costs" + "".join(("%+.3f" % r["account"]["avg_R"]).rjust(w) for r in rows))
        lines.append("%-22s" % "  same, no trend" + "".join(
            ("%+.3f" % r["no_trend"]["account_avg_R"]).rjust(w) for r in rows))
    lines.append("%-22s" % "verdict" + "".join(r["verdict"].rjust(w) for r in rows))
    lines.append("%-22s" % "verdict, no trend" + "".join(r["verdict_no_trend"].rjust(w) for r in rows))
    lines.append("")
    t = doc.get("trend")
    if t:
        lines.append("Past trend: %+.3f %% a day on average (%+.1f %% a year) in the drawn days. Without it the "
                     "average R moves by the \"trend's part\" row: that much of the result only repeats the past "
                     "climb or slide." % (t["daily_pct"], t["yearly_pct"]))
    if ci:
        a = ci["account_currency"]
        lines.append("In %s: %s share%s (%s, sized %s), fees %s an order, %s a round trip%s. Verdicts use the "
                     "result after fees%s." % (
                         a, fmt_qty(ci["qty"]), "" if ci["qty"] == 1 else "s", _m(ci["position"], a), ci["sized"], _m(ci["fee_per_order"], a), _m(ci["fees"], a),
                         (", rate from %s: %.6g %s per 1 %s, its daily moves drawn on the same days as the "
                          "stock's" % (ci["pair"], ci["fx"], a, "GBP" if cur == "GBp" else cur)) if ci.get("fx") else "",
                         " and the exchange rate" if ci.get("fx") else ""))
    lines.append("Reward:risk %g. Best holding period by average R: %d days." % (p["target_r"], doc["best_days"]))
    e = doc.get("earnings")
    if doc["data"].get("instrument") == "ETF":
        lines.append("An ETF (a fund that holds a whole index): no earnings dates of its own, but the big companies "
                     "inside it still report and can move it.")
    if e:
        inside = [r["days"] for r in rows if r["earnings_inside"]]
        lines.append("Earnings %s%s: %s." % (e["date"], " (estimated: %s)" % e["basis"] if e.get("estimated") else "",
                                            ("INSIDE the %s-day window(s): a report can gap the price past the stop "
                                             "or the target, and the replays do not know the date"
                                             % "/".join(map(str, inside))) if inside else
                                            "after every simulated window"))
    for ev in doc.get("macro") or []:
        inside = [str(r["days"]) for r in rows if ev in r["macro_inside"]]
        if inside:
            lines.append("Macro: %s %s (%s %s) falls inside the %s-day window(s)." % (
                ev["date"], ev["name"], ev.get("time", ""), ev.get("tz", ""), "/".join(inside)))
    if doc.get("explore"):
        lines.append("")
        lines.append("Other stops and targets on the same replays (%s runs each), best average profit a share first:"
                     % "{:,}".format(EXPLORE_REPLAYS))
        for x in doc["explore"]:
            lines.append("  stop %s (%.2fx the distance), target %s (%gR), %2d days: target %s, stop %s, avg R %+.3f, "
                         "avg P/L %+.2f a share" % (_m(x["stop"], cur), x["stop_x"], _m(x["target"], cur), x["target_r"],
                                                    x["days"], pc(x["p_target"]), pc(x["p_stop"]), x["avg_R"],
                                                    x["avg_pnl_per_share"]))
    lines.append("")
    for wn in doc.get("warnings") or []:
        lines.append("Note: " + wn + ".")
    lines.append(doc["note"] + " Repeat with --seed %d. Not financial advice." % doc["seed"])
    return lines


def compute_swing(a):
    now = parse_now(a.now)
    plan = load_swing_plan(a, now)
    rng = a.history
    if a.offline:
        text, source = read_offline_daily(a.offline, plan["symbol"], rng), "offline"
    else:
        text, source = fetch_daily(plan["symbol"], rng), "yahoo"
    vix_text = None
    if a.vix != "off":
        try:
            vix_text = read_offline_daily(a.offline, VIX_SYMBOL, rng) if a.offline else fetch_daily(VIX_SYMBOL, rng)
        except TMError:
            vix_text = None
    if a.days:
        try:
            hs = [int(x) for x in re.split(r"[,\s]+", a.days.strip()) if x]
        except ValueError:
            raise TMError("--days wants trading days like 5,10,15")
    elif plan.get("hold_days"):
        hs = [int(plan["hold_days"])]
    else:
        hs = list(SWING_DAYS)
    start = datetime.date.fromisoformat(plan["date"]) if plan.get("date") else \
        datetime.date.fromisoformat(markets.market_status(plan["exchange"], now)["date"])
    earn = earnings_info(plan["symbol"], plan["exchange"], a.earnings or plan["raw"].get("earnings_date"),
                         a.earnings_file, start, offline=bool(a.offline))
    try:
        events = markets.load_macro(a.macro)
    except markets.MarketError as e:
        raise TMError(str(e))
    end = markets.add_trading_days(plan["exchange"], start, max(hs))
    macro = [e for e in markets.macro_between(start + datetime.timedelta(days=1), end, events,
                                              markets.regions_for(plan["symbol"]))]
    costs = load_costs_config(a.config)
    if a.fee is not None:
        costs["fee_per_order"] = a.fee
    if a.fractional:
        costs["fractional"] = True
    if a.qty is not None:
        costs["_qty_given"] = True
    cur = markets.currency_of(plan["symbol"]) or "USD"
    acct = str(costs.get("account_currency") or "EUR")
    fx_text = None
    if acct != ("GBP" if cur == "GBp" else cur):
        pair = markets.fx_pair(acct, cur)
        try:
            fx_text = read_offline_daily(a.offline, pair, rng) if a.offline else fetch_daily(pair, rng)
        except TMError:
            fx_text = None
    return swing_machine(text, plan, now, hs, a.replays, a.seed, vix_text, a.vix, earn, macro, a.explore,
                         source, rng, fx_text, costs, a.fx, a.qty)


def cmd_swing(a):
    doc = compute_swing(a)
    if a.write:
        _write(a.write, doc)
    if a.json:
        print(json.dumps(doc, indent=2))
    else:
        print("\n".join(swing_report(doc)))
        if a.write:
            print("Wrote %s." % a.write)
        print("Next: /trader-budget sizes it (trader-exit plan --hold-days N writes the plan).")
    return 0


# ---------------------------------------------------------------- commands

def _write(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
        fh.write("\n")


def compute(a):
    now = parse_now(a.now)
    plan = load_plan(a, now)
    if a.offline:
        text, source = read_offline(a.offline, plan["symbol"]), "offline"
    else:
        text, source = fetch_chart(plan["symbol"]), "yahoo"
    costs = load_costs_config(getattr(a, "config", None))
    if getattr(a, "fee", None) is not None:
        costs["fee_per_order"] = a.fee
    if getattr(a, "fractional", False):
        costs["fractional"] = True
    fx = getattr(a, "fx", None)
    acct = str(costs.get("account_currency") or "EUR")
    if fx is None and acct != "USD" and not a.offline:
        try:
            fx = markets.fetch_fx(acct, "USD")["rate"]
        except markets.FXError:
            fx = None
    return time_machine(text, plan, now, a.replays, a.seed, a.window, a.until, source, costs, fx,
                        getattr(a, "qty", None))


def cmd_run(a):
    doc = compute(a)
    if a.write:
        _write(a.write, doc)
    if a.json:
        slim = dict(doc, mc={k: v for k, v in doc["mc"].items() if k != "sample_paths"})
        print(json.dumps(slim, indent=2))
    else:
        print("\n".join(report(doc)))
        if a.write:
            print("Wrote %s." % a.write)
        print("Next: /trader-budget sizes it to your budget and your max loss per trade.")
    return 0


def cmd_chart(a):
    if a.from_file:
        if not os.path.exists(a.from_file):
            raise TMError("no %s: run timemachine.py run --write first" % a.from_file)
        try:
            with open(a.from_file, encoding="utf-8") as fh:
                doc = json.load(fh)
            doc["mc"]["bands"]
        except (ValueError, KeyError, TypeError):
            raise TMError("%s is not a time machine result" % a.from_file)
    else:
        doc = compute(a)
    print("\n".join(render_chart(doc)))
    print("\n".join([doc.get("verdict", "")] + list(doc.get("verdict_notes") or [])))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Time Machine: replay a planned day trade (trader-timemachine).")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--plan", default="trader/plan.json", help="the plan from trader-exit")
        p.add_argument("--symbol", help="or give the plan as flags: ticker")
        p.add_argument("--side", default="buy", choices=["buy", "sell"])
        p.add_argument("--date", help="the plan's day, YYYY-MM-DD (default today, New York)")
        p.add_argument("--entry", type=float)
        p.add_argument("--stop", type=float)
        p.add_argument("--target", type=float)
        p.add_argument("--entry-time", help='the entry bar\'s close, e.g. "10:15 AM"')
        p.add_argument("--setup", default="orb")
        p.add_argument("--or-minutes", type=int, default=15)
        p.add_argument("--stop-rule", default="auto", choices=["auto", "or_mid", "or_low", "or_high", "pct"])
        p.add_argument("--replays", type=int, default=10000)
        p.add_argument("--seed", type=int, default=19)
        p.add_argument("--window", type=int, default=2, help="draw from the same time of day +- this many bars")
        p.add_argument("--until", help="end each replay at this time (default 16:00, the close)")
        p.add_argument("--offline", metavar="FILE", help="a saved Yahoo chart JSON (.json or .json.gz), no network")
        p.add_argument("--now", help='pretend it is this time ("2026-10-19 10:15" New York, or ISO with Z)')
        p.add_argument("--config", default="trader/config.json", help="your trader-budget rules: currency, fee, size")
        p.add_argument("--qty", type=float, help="shares for the costs, fractions allowed (default: sized like "
                       "trader-budget)")
        p.add_argument("--fractional", action="store_true", help="size in fractions of a share (6 decimals), "
                       "like \"fractional\": true")
        p.add_argument("--fee", type=float, help="fee per order in your currency (default fee_per_order, EUR 1)")
        p.add_argument("--fx", type=float, help="your currency per 1 USD (default: Yahoo EURUSD=X)")

    p = sub.add_parser("run", help="replay the plan: 10,000 simulated sessions plus the history")
    common(p)
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="save the result (default trader/timemachine.json)")
    p = sub.add_parser("swing", help="replay a swing trade over 5, 10 and 15 trading days (daily bars)")
    p.add_argument("--plan", default="trader/plan.json", help="a trader-exit plan with hold_days")
    p.add_argument("--symbol", help="or give the trade as flags: ticker (AAPL, SAP.DE, 7203.T ...)")
    p.add_argument("--entry", type=float, help="entry price (default: the last close)")
    p.add_argument("--stop", help="stop price, or pct:X under the entry")
    p.add_argument("--target", help="target price, pct:X over the entry, or 2R")
    p.add_argument("--date", help="the entry day, YYYY-MM-DD (default today on the exchange)")
    p.add_argument("--days", help="holding periods in trading days (default 5,10,15, or the plan's hold_days)")
    p.add_argument("--history", default="2y", choices=SWING_RANGES, help="daily bars to draw from (at least 2y)")
    p.add_argument("--vix", default="auto", help="auto (scale swings by the VIX now vs its average), off, or a number")
    p.add_argument("--earnings", help="next earnings date YYYY-MM-DD (else trader/earnings.json, else SEC estimate)")
    p.add_argument("--earnings-file", default="trader/earnings.json")
    p.add_argument("--macro", default="trader/macro.json", help="extra macro dates (built-in: Fed, ECB)")
    p.add_argument("--explore", action="store_true", help="also try other stops and targets")
    p.add_argument("--replays", type=int, default=10000)
    p.add_argument("--seed", type=int, default=19)
    p.add_argument("--offline", metavar="DIR", help="saved daily charts <SYM>-2y1d.json, ^VIX-2y1d.json, EURUSD=X-2y1d.json")
    p.add_argument("--config", default="trader/config.json", help="your trader-budget rules: currency, fee, size")
    p.add_argument("--qty", type=float, help="shares for the results in your currency, fractions allowed "
                   "(default: sized like trader-budget)")
    p.add_argument("--fractional", action="store_true", help="size in fractions of a share (6 decimals), "
                   "like \"fractional\": true in the config")
    p.add_argument("--fee", type=float, help="fee per order in your currency (default: fee_per_order, EUR 1)")
    p.add_argument("--fx", type=float, help="your currency per 1 unit of the stock's (default: Yahoo, e.g. EURUSD=X)")
    p.add_argument("--now", help='pretend it is this time ("2026-12-10 10:15" New York, or ISO with Z)')
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", nargs="?", const="trader/timemachine-swing.json", metavar="PATH",
                   help="save the result (default trader/timemachine-swing.json)")
    p = sub.add_parser("chart", help="ASCII fan chart of the replays")
    common(p)
    p.add_argument("--from", dest="from_file", nargs="?", const="trader/timemachine.json", metavar="PATH",
                   help="draw a saved result instead of running again")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"run": cmd_run, "chart": cmd_chart, "swing": cmd_swing}[a.cmd](a)
    except TMError as e:
        print("timemachine.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
