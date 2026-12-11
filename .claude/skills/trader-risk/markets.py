#!/usr/bin/env python3
"""Exchanges, their clocks and calendars, Yahoo tickers and macro dates.
Standard library only (no zoneinfo: the tools promise Python 3.8).

One file, copied byte for byte into every skill that needs it (trader-alerts,
trader-exit, trader-news, trader-timemachine, trader-journal), so each skill
folder still works on its own. tests/test_markets.py checks the copies match.

Exchanges (the ticker's Yahoo suffix picks one):
  NYSE      no suffix (AAPL, BRK.B)  New York      09:30-16:00, early close 13:00
  XETRA     .DE                      Frankfurt     09:00-17:30
  EURONEXT  .PA (Paris) .AS (Amst.)  Paris         09:00-17:30, half days 14:05
  LSE       .L                       London        08:00-16:30, half days 12:30
  TSE       .T                       Tokyo         09:00-11:30 and 12:30-15:30

Clocks: US daylight time (second Sunday of March to first Sunday of November,
2:00 local), EU summer time (last Sunday of March to last Sunday of October,
01:00 UTC, also used by London), Tokyo has none (UTC+9).

Calendars: the 2026 and 2027 holidays. Outside those years a day counts as a
trading day if it is a weekday, and calendar_known says so.
  NYSE      https://www.nyse.com/markets/hours-calendars (read 2026-10-13)
  EURONEXT  https://www.euronext.com/en/trading/trading-hours-holidays (read 2026-12-10)
  LSE       https://www.londonstockexchange.com/en/resources/markets-products/business-days (read 2026-12-10)
  TSE       https://www.jpx.co.jp/english/corporate/about-jpx/calendar/index.html (read 2026-12-10)
  XETRA     Deutsche Boerse's Xetra trading calendar (its page did not load on
            2026-12-10; the list is the standard one: New Year, Good Friday,
            Easter Monday, 1 May, 24, 25, 26 and 31 December on weekdays)

Macro dates (MACRO_EVENTS): Fed rate decisions from
https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm and ECB rate
decisions from https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html
(both read 2026-12-10). Euro-area inflation (Eurostat's flash estimate and
the final HICP, 11:00 Luxembourg) from Eurostat's release calendar,
https://ec.europa.eu/eurostat/o/calendars/eventsIcal?theme=2&category=2
(read 2026-12-11). US CPI dates are not built in: bls.gov turns automated
requests away and FRED lists only past releases. Add them, or any other date,
to trader/macro.json and every tool that reads macro dates picks them up:
  {"events": [{"date": "2027-01-13", "time": "08:30", "region": "US",
               "kind": "inflation", "name": "US CPI (December)"}]}

Exchange rates (fetch_fx): Yahoo's currency pairs, e.g. EURUSD=X (dollars per
euro). fx_rate() turns one into "account currency per 1 unit of the stock's
currency" (per 1 GBP for London's pence).
"""

import datetime
import json
import os
import urllib.error
import urllib.parse
import urllib.request

EPOCH = datetime.datetime(1970, 1, 1)
CALENDAR_YEARS = (2026, 2027)


def _t(text):
    h, m = text.split(":")
    return datetime.time(int(h), int(m))


EXCHANGES = {
    "NYSE": {
        "name": "NYSE / Nasdaq", "city": "New York", "clock": "us", "std": -5, "currency": "USD",
        "open": "09:30", "close": "16:00", "early": "13:00", "lunch": None,
        "holidays": {
            "2026-01-01": "New Year's Day", "2026-01-19": "Martin Luther King, Jr. Day",
            "2026-02-16": "Washington's Birthday", "2026-04-03": "Good Friday", "2026-05-25": "Memorial Day",
            "2026-06-19": "Juneteenth National Independence Day", "2026-07-03": "Independence Day (observed)",
            "2026-09-07": "Labor Day", "2026-11-26": "Thanksgiving Day", "2026-12-25": "Christmas Day",
            "2027-01-01": "New Year's Day", "2027-01-18": "Martin Luther King, Jr. Day",
            "2027-02-15": "Washington's Birthday", "2027-03-26": "Good Friday", "2027-05-31": "Memorial Day",
            "2027-06-18": "Juneteenth National Independence Day (observed)",
            "2027-07-05": "Independence Day (observed)", "2027-09-06": "Labor Day",
            "2027-11-25": "Thanksgiving Day", "2027-12-24": "Christmas Day (observed)",
        },
        "early_close": {"2026-11-27": "day after Thanksgiving", "2026-12-24": "Christmas Eve",
                        "2027-11-26": "day after Thanksgiving"},
    },
    "XETRA": {
        "name": "Xetra", "city": "Frankfurt", "clock": "eu", "std": 1, "currency": "EUR",
        "open": "09:00", "close": "17:30", "early": None, "lunch": None,
        "holidays": {
            "2026-01-01": "New Year's Day", "2026-04-03": "Good Friday", "2026-04-06": "Easter Monday",
            "2026-05-01": "Labour Day", "2026-12-24": "Christmas Eve", "2026-12-25": "Christmas Day",
            "2026-12-31": "New Year's Eve",
            "2027-01-01": "New Year's Day", "2027-03-26": "Good Friday", "2027-03-29": "Easter Monday",
            "2027-12-24": "Christmas Eve", "2027-12-31": "New Year's Eve",
        },
        "early_close": {},
    },
    "EURONEXT": {
        "name": "Euronext Paris / Amsterdam", "city": "Paris", "clock": "eu", "std": 1, "currency": "EUR",
        "open": "09:00", "close": "17:30", "early": "14:05", "lunch": None,
        "holidays": {
            "2026-01-01": "New Year's Day", "2026-04-03": "Good Friday", "2026-04-06": "Easter Monday",
            "2026-05-01": "Labour Day", "2026-12-25": "Christmas Day",
            "2027-01-01": "New Year's Day", "2027-03-26": "Good Friday", "2027-03-29": "Easter Monday",
        },
        "early_close": {"2026-12-24": "Christmas Eve", "2026-12-31": "New Year's Eve",
                        "2027-12-24": "Christmas Eve", "2027-12-31": "New Year's Eve"},
    },
    "LSE": {
        "name": "London Stock Exchange", "city": "London", "clock": "eu", "std": 0, "currency": "GBp",
        "open": "08:00", "close": "16:30", "early": "12:30", "lunch": None,
        "holidays": {
            "2026-01-01": "New Year's Day", "2026-04-03": "Good Friday", "2026-04-06": "Easter Monday",
            "2026-05-04": "Early May Bank Holiday", "2026-05-25": "Spring Bank Holiday",
            "2026-08-31": "Summer Bank Holiday", "2026-12-25": "Christmas Day",
            "2026-12-28": "Boxing Day (substitute)",
            "2027-01-01": "New Year's Day", "2027-03-26": "Good Friday", "2027-03-29": "Easter Monday",
            "2027-05-03": "Early May Bank Holiday", "2027-05-31": "Spring Bank Holiday",
            "2027-08-30": "Summer Bank Holiday", "2027-12-27": "Christmas Day (substitute)",
            "2027-12-28": "Boxing Day (substitute)",
        },
        "early_close": {"2026-12-24": "Christmas Eve", "2026-12-31": "New Year's Eve",
                        "2027-12-24": "Christmas Eve", "2027-12-31": "New Year's Eve"},
    },
    "TSE": {
        "name": "Tokyo Stock Exchange", "city": "Tokyo", "clock": "jp", "std": 9, "currency": "JPY",
        "open": "09:00", "close": "15:30", "early": None, "lunch": ("11:30", "12:30"),
        "holidays": {
            "2026-01-01": "New Year's Day", "2026-01-02": "Market Holiday", "2026-01-12": "Coming of Age Day",
            "2026-02-11": "National Foundation Day", "2026-02-23": "Emperor's Birthday",
            "2026-03-20": "Vernal Equinox", "2026-04-29": "Showa Day", "2026-05-04": "Greenery Day",
            "2026-05-05": "Children's Day", "2026-05-06": "Constitution Memorial Day (observed)",
            "2026-07-20": "Marine Day", "2026-08-11": "Mountain Day", "2026-09-21": "Respect for the Aged Day",
            "2026-09-22": "Holiday", "2026-09-23": "Autumnal Equinox", "2026-10-12": "Sports Day",
            "2026-11-03": "Culture Day", "2026-11-23": "Labor Thanksgiving Day", "2026-12-31": "Market Holiday",
            "2027-01-01": "New Year's Day", "2027-01-11": "Coming of Age Day",
            "2027-02-11": "National Foundation Day", "2027-02-23": "Emperor's Birthday",
            "2027-03-22": "Vernal Equinox (observed)", "2027-04-29": "Showa Day",
            "2027-05-03": "Constitution Memorial Day", "2027-05-04": "Greenery Day",
            "2027-05-05": "Children's Day", "2027-07-19": "Marine Day", "2027-08-11": "Mountain Day",
            "2027-09-20": "Respect for the Aged Day", "2027-09-23": "Autumnal Equinox",
            "2027-10-11": "Sports Day", "2027-11-03": "Culture Day", "2027-11-23": "Labor Thanksgiving Day",
            "2027-12-31": "Market Holiday",
        },
        "early_close": {},
    },
}

SUFFIXES = {"DE": "XETRA", "PA": "EURONEXT", "AS": "EURONEXT", "L": "LSE", "T": "TSE"}
# other Yahoo exchange suffixes: kept as they are (not supported for clocks, but
# never turned into a share-class dash like BRK.B -> BRK-B)
OTHER_SUFFIXES = {"F", "DU", "HM", "HA", "MU", "SG", "BE", "MI", "MC", "SW", "BR", "LS", "VI", "CO", "ST",
                  "OL", "HE", "IR", "TO", "V", "AX", "HK", "SS", "SZ", "KS", "KQ", "TW", "SI", "NS", "BO"}
ALIASES = {"NYSE": "NYSE", "NASDAQ": "NYSE", "US": "NYSE", "XETRA": "XETRA", "XETR": "XETRA", "GER": "XETRA",
           "FRANKFURT": "XETRA", "EURONEXT": "EURONEXT", "PARIS": "EURONEXT", "AMSTERDAM": "EURONEXT",
           "LSE": "LSE", "LONDON": "LSE", "TSE": "TSE", "TOKYO": "TSE", "JPX": "TSE"}
CURRENCY_SIGNS = {"USD": "$", "EUR": "EUR ", "GBp": "GBp ", "GBP": "GBP ", "JPY": "JPY "}


class MarketError(Exception):
    pass


# ---------------------------------------------------------------- tickers

def suffix(sym):
    s = str(sym or "").strip().upper()
    return s.rsplit(".", 1)[1] if "." in s else ""


def exchange_of(sym):
    """The exchange key for a ticker: NYSE for a plain US ticker (BRK.B too),
    XETRA / EURONEXT / LSE / TSE by suffix, None for any other suffix."""
    suf = suffix(sym)
    if not suf:
        return "NYSE"
    if suf in SUFFIXES:
        return SUFFIXES[suf]
    if suf in OTHER_SUFFIXES:
        return None
    return "NYSE"  # a share class: BRK.B, BF.B


def resolve(market):
    """'xetra', 'Tokyo', 'TSE' ... -> an EXCHANGES key."""
    key = ALIASES.get(str(market or "").strip().upper())
    if not key:
        raise MarketError("unknown market %r: use one of nyse, xetra, euronext, lse, tse" % market)
    return key


def yahoo_symbol(sym):
    """Our ticker -> Yahoo's. A share class dot becomes a dash (BRK.B -> BRK-B);
    an exchange suffix stays (SAP.DE, 7203.T, VOD.L, AIR.PA, ASML.AS)."""
    s = str(sym or "").strip().upper()
    suf = suffix(s)
    if suf in SUFFIXES or suf in OTHER_SUFFIXES:
        return s
    return s.replace(".", "-")


def currency_of(sym):
    ex = exchange_of(sym)
    return EXCHANGES[ex]["currency"] if ex else None


def money(x, currency="USD"):
    """'$364.18', 'EUR 230.00', 'JPY 3,373', 'GBp 512.40'."""
    sign = CURRENCY_SIGNS.get(currency or "USD", (currency or "") + " ")
    if currency == "JPY":
        return "%s%s" % (sign, "{:,.0f}".format(x) if abs(x - round(x)) < 0.005 else "{:,.1f}".format(x))
    return "%s%s" % (sign, "{:,.2f}".format(x))


# ---------------------------------------------------------------- clocks

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def _last_sunday(year, month):
    d = datetime.date(year + (month == 12), month % 12 + 1, 1) - datetime.timedelta(days=1)
    return d - datetime.timedelta(days=(d.weekday() + 1) % 7)


def utc_offset(ex, utc):
    """Hours from UTC for the exchange's city at this UTC moment."""
    e = EXCHANGES[ex]
    naive = utc.replace(tzinfo=None)
    y = naive.year
    if e["clock"] == "us":
        start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))
        end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))
        return e["std"] + (1 if start <= naive < end else 0)
    if e["clock"] == "eu":
        start = datetime.datetime.combine(_last_sunday(y, 3), datetime.time(1, 0))
        end = datetime.datetime.combine(_last_sunday(y, 10), datetime.time(1, 0))
        return e["std"] + (1 if start <= naive < end else 0)
    return e["std"]


def to_local(ex, utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=utc_offset(ex, utc))


def local_to_utc(ex, local):
    std = EXCHANGES[ex]["std"]
    for off in (std + 1, std):
        utc = local - datetime.timedelta(hours=off)
        if utc_offset(ex, utc) == off:
            return utc
    return local - datetime.timedelta(hours=std)


def utc_of(ts):
    return EPOCH + datetime.timedelta(seconds=int(ts))


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)


# ---------------------------------------------------------------- calendars

def trading_day(ex, d):
    """(is_trading_day, reason)."""
    if d.weekday() >= 5:
        return False, "weekend"
    name = EXCHANGES[ex]["holidays"].get(d.isoformat())
    if name:
        return False, "%s holiday: %s" % (ex, name)
    return True, ""


def session(ex, d):
    """(open, close) local times, or None when closed all day. A half day closes early."""
    ok, _ = trading_day(ex, d)
    if not ok:
        return None
    e = EXCHANGES[ex]
    close = e["early"] if d.isoformat() in e["early_close"] and e["early"] else e["close"]
    return _t(e["open"]), _t(close)


def next_trading_day(ex, d):
    d += datetime.timedelta(days=1)
    for _ in range(30):
        if trading_day(ex, d)[0]:
            return d
        d += datetime.timedelta(days=1)
    raise MarketError("no trading day for %s within 30 days of %s" % (ex, d))


def add_trading_days(ex, d, n):
    """The date n trading days after d (d itself not counted)."""
    for _ in range(n):
        d = next_trading_day(ex, d)
    return d


def trading_days_between(ex, a, b):
    """Trading days after a up to and including b."""
    n, d = 0, a
    while d < b:
        d += datetime.timedelta(days=1)
        if trading_day(ex, d)[0]:
            n += 1
    return n


def market_status(ex, now):
    """Is the exchange open at this UTC moment? Local times, next open."""
    e = EXCHANGES[ex]
    local = to_local(ex, now)
    d = local.date()
    ok, reason = trading_day(ex, d)
    st = {"market": ex, "name": e["name"], "city": e["city"], "now_local": local.strftime("%Y-%m-%d %H:%M"),
          "utc_offset": utc_offset(ex, now), "date": d.isoformat(), "weekday": local.strftime("%A"),
          "calendar_known": d.year in CALENDAR_YEARS, "open": False, "reason": reason,
          "early_close": e["early_close"].get(d.isoformat())}
    s = session(ex, d)
    if s:
        o, c = s
        st["opens"], st["closes"] = o.strftime("%H:%M"), c.strftime("%H:%M")
        t = local.time()
        lunch = e["lunch"]
        if lunch:
            st["lunch"] = "%s-%s" % lunch
        if o <= t < c:
            if lunch and _t(lunch[0]) <= t < _t(lunch[1]):
                st["reason"] = "lunch break until %s" % lunch[1]
            else:
                st["open"] = True
                st["reason"] = "regular session"
        elif t < o:
            st["reason"] = "before the open"
        else:
            st["reason"] = "after the close"
    nd = d if (s and local.time() < s[0]) else d + datetime.timedelta(days=1)
    for _ in range(30):
        ns = session(ex, nd)
        if ns:
            st["next_open"] = "%s %s" % (nd.isoformat(), ns[0].strftime("%H:%M"))
            break
        nd += datetime.timedelta(days=1)
    return st


# ---------------------------------------------------------------- macro dates

MACRO_EVENTS = [
    # Fed: the FOMC statement at 14:00 New York on the meeting's second day
    {"date": d, "time": "14:00", "tz": "New York", "region": "US", "kind": "rates",
     "name": "Fed rate decision (FOMC)"}
    for d in ("2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16",
              "2026-10-28", "2026-12-09", "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
              "2027-07-28", "2027-09-15", "2027-10-27", "2027-11-17")
] + [
    # ECB: the monetary policy decision at 14:15 Frankfurt, press conference 14:45
    {"date": d, "time": "14:15", "tz": "Frankfurt", "region": "EU", "kind": "rates",
     "name": "ECB rate decision"}
    for d in ("2026-12-17", "2027-02-04", "2027-03-18", "2027-04-29", "2027-06-10", "2027-07-22",
              "2027-09-09", "2027-10-28", "2027-12-16")
] + [
    # Eurostat: euro-area inflation, 11:00 Luxembourg (= Frankfurt time)
    {"date": d, "time": "11:00", "tz": "Frankfurt", "region": "EU", "kind": "inflation", "name": n}
    for d, n in [(d, "Euro-area inflation, flash estimate") for d in (
        "2027-01-06", "2027-02-02", "2027-03-02", "2027-04-01", "2027-05-03", "2027-06-01", "2027-07-01",
        "2027-08-03", "2027-09-01", "2027-10-01", "2027-11-04", "2027-12-01")] +
    [(d, "Euro-area inflation (HICP), final") for d in (
        "2026-12-17", "2027-01-19", "2027-02-24", "2027-03-17", "2027-04-19", "2027-05-20", "2027-06-17",
        "2027-07-19", "2027-08-18", "2027-09-17", "2027-10-19", "2027-11-17", "2027-12-17")]
]
MACRO_COVERS = "2026-12-10 to 2027-12-31"


def load_macro(path="trader/macro.json"):
    """The built-in dates plus any in trader/macro.json, sorted by date."""
    events = [dict(e, source="built-in") for e in MACRO_EVENTS]
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except ValueError as e:
            raise MarketError("%s is not valid JSON: %s" % (path, e))
        items = doc.get("events", []) if isinstance(doc, dict) else doc
        for e in items if isinstance(items, list) else []:
            if not isinstance(e, dict) or not e.get("date") or not e.get("name"):
                raise MarketError("%s: every event needs a date and a name" % path)
            try:
                datetime.date.fromisoformat(str(e["date"]))
            except ValueError:
                raise MarketError("%s: %r is not a date like 2027-01-13" % (path, e["date"]))
            events.append(dict(e, source=path))
    return sorted(events, key=lambda e: (str(e["date"]), str(e.get("time") or "")))


def macro_between(start, end, events=None, regions=None):
    """Macro events with start <= date <= end (dates or ISO strings)."""
    a, b = str(start)[:10], str(end)[:10]
    out = []
    for e in (MACRO_EVENTS if events is None else events):
        if a <= str(e["date"]) <= b and (not regions or e.get("region") in regions):
            out.append(e)
    return sorted(out, key=lambda e: (str(e["date"]), str(e.get("time") or "")))


def regions_for(sym):
    """The central banks that move this ticker most: the Fed for everything,
    the ECB too for euro-area listings."""
    ex = exchange_of(sym)
    return ("US", "EU") if ex in ("XETRA", "EURONEXT") else ("US",) if ex == "NYSE" else ("US", "EU", "UK", "JP")


# ---------------------------------------------------------------- exchange rates

FX_HOSTS = ("query2", "query1")
UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"


class FXError(Exception):
    pass


def fx_pair(account, currency):
    """Yahoo's pair for the rate: EUR account, USD stock -> EURUSD=X. Pence trade as GBP."""
    cur = "GBP" if currency == "GBp" else currency
    return "%s%s=X" % (account, cur)


def fx_rate(pair_price, currency):
    """EURUSD=X 1.08 (dollars per euro) -> 0.9259 euro per dollar: account per 1 unit
    of the stock's currency (per 1 GBP for pence; trader-budget divides by 100)."""
    if not pair_price or pair_price <= 0:
        raise FXError("no exchange rate")
    return 1.0 / float(pair_price)


def _fx_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_fx(account, currency, getter=None, rng="1d"):
    """The live rate from Yahoo: {"rate", "pair", "pair_price", "time", "source"}.
    rate is account currency per 1 unit of currency (1.0 when they match).
    With rng (e.g. "2y") the result also has "history": [(date, rate)] of daily closes."""
    if account == ("GBP" if currency == "GBp" else currency):
        return {"rate": 1.0, "pair": None, "pair_price": 1.0, "time": None, "source": "same currency"}
    pair = fx_pair(account, currency)
    get = getter or _fx_get
    last = None
    for host in FX_HOSTS:
        url = "https://%s.finance.yahoo.com/v8/finance/chart/%s?range=%s&interval=1d" % (
            host, urllib.parse.quote(pair), rng)
        try:
            text = get(url)
            break
        except urllib.error.HTTPError as e:
            last = "HTTP %s" % e.code
        except (urllib.error.URLError, OSError) as e:
            last = str(getattr(e, "reason", e))
    else:
        raise FXError("could not get %s from Yahoo (%s): pass --fx RATE" % (pair, last))
    return parse_fx(text, pair, currency)


def parse_fx(text, pair, currency):
    try:
        res = json.loads(text)["chart"]["result"][0]
        meta = res.get("meta") or {}
    except (ValueError, KeyError, TypeError, IndexError):
        raise FXError("Yahoo returned no chart for %s" % pair)
    price = meta.get("regularMarketPrice")
    if not isinstance(price, (int, float)) or price <= 0:
        raise FXError("Yahoo has no price for %s" % pair)
    t = meta.get("regularMarketTime")
    out = {"rate": round(fx_rate(price, currency), 8), "pair": pair, "pair_price": float(price),
           "time": utc_of(t).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None, "source": "yahoo"}
    closes = ((((res.get("indicators") or {}).get("quote") or [{}])[0]) or {}).get("close") or []
    hist = {}
    for ts, c in zip(res.get("timestamp") or [], closes):
        if ts and c:
            hist[utc_of(ts).date().isoformat()] = 1.0 / float(c)
    out["history"] = sorted(hist.items())
    return out
