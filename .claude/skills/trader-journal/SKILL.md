---
name: trader-journal
description: >-
  Trade Journal. Logs the trades you would have taken ("I would have bought
  SAP.DE at 230 today, target 250, stop 220", holding time optional) and
  tracks them against real daily prices from Yahoo: whether the stop or the
  target was hit first and on which day, gaps through either at the open, a
  time exit after the holding days, or your own early close ("sold SAP.DE
  today at 245"). On request it shows every entry with today's price, the
  profit or loss in percent and in R, and your overall balance (hit rate,
  summed R, money per currency). Works for NYSE/Nasdaq, Xetra (.DE), Euronext
  (.PA, .AS), London (.L) and Tokyo (.T). Saves trader/journal.json. Never
  places an order. Use when the user says "I would have bought", "log this
  trade", "paper trade", "add to my journal", "I sold", "close my SAP trade",
  "how are my trades doing", "journal status", "what's my balance", "did my
  stop get hit".
argument-hint: "add --symbol SAP.DE --entry 230 --target 250 --stop 220 [--hold-days 10] | close | status"
---

# trader-journal

The Trade Journal is a notebook for trades you did not take. You say what
you would have bought, at what price, with which stop and target; the journal
checks the real prices day by day and tells you honestly how it would have
gone. It is the cheapest way to find out whether your ideas work before any
money is at risk. It never places an order and it never talks to a broker.
Not financial advice.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).
Run it from the repository root, so the journal lands in `trader/journal.json`.

```bash
python3 "${CLAUDE_SKILL_DIR}/journal.py" add --symbol SAP.DE --entry 230 --target 250 --stop 220
python3 "${CLAUDE_SKILL_DIR}/journal.py" add --symbol AAPL --entry 352.27 --target 380 --stop 338 --hold-days 10
python3 "${CLAUDE_SKILL_DIR}/journal.py" add --symbol 7203.T --entry 3373 --target 3650 --stop 3220 --qty 100
python3 "${CLAUDE_SKILL_DIR}/journal.py" close --symbol SAP.DE --price 245        # sold today at 245
python3 "${CLAUDE_SKILL_DIR}/journal.py" close --id 3 --price 245 --date 2026-12-14
python3 "${CLAUDE_SKILL_DIR}/journal.py" status                                   # all entries + balance
python3 "${CLAUDE_SKILL_DIR}/journal.py" status --json
python3 "${CLAUDE_SKILL_DIR}/journal.py" remove --id 3                            # a typo, not a loss
```

Other flags: `--journal PATH` (before the command) for another file,
`--date YYYY-MM-DD` on add and close (default: today on the stock's own
exchange), `--note TEXT`, `--qty N` for a money balance, `--now` to pin the
clock, `--offline DIR` on status (saved charts named `<SYM>-1d.json`).

## Turning what the user says into a command

| the user says | command |
| --- | --- |
| "Ich hätte heute SAP.DE zu 230 Euro gekauft, Ziel 250, Stop 220" | `add --symbol SAP.DE --entry 230 --target 250 --stop 220` |
| "... und maximal zwei Wochen gehalten" | add `--hold-days 10` (trading days: one week is 5) |
| "letzten Montag" | add `--date` with that date |
| "SAP.DE heute zu 245 verkauft" | `close --symbol SAP.DE --price 245` |
| "Wie stehen meine Trades?" / "Bilanz?" | `status` |

- Ask for the stop or the target if one is missing: the journal needs both,
  because the whole point is to see which one comes first.
- A price in words ("230 Euro") is just the number; the currency comes from
  the ticker (EUR for .DE, .PA, .AS; JPY for .T; pence, GBp, for .L, as Yahoo
  quotes London; USD for US tickers).
- Use the ticker with its suffix: SAP.DE, not SAP (that is the US ADR).
- If there are two open entries in one ticker, close asks for `--id`.

## How a trade is judged

- The days AFTER the entry day are checked in order, on the stock's own
  exchange calendar. The entry day itself is not: a daily bar cannot say
  whether its low came before or after the buy.
- A gap through the stop at the open fills at the open (a worse loss than
  planned); a gap over the target fills at the open too (a better win).
- A day that touches both the stop and the target counts as the stop, the
  conservative call.
- With `--hold-days N`, a trade still open after N trading days is closed at
  that day's close ("time").
- Your own close counts on its day at your price, unless the stop or the
  target was hit on an EARLIER day: then that hit counts and the status says
  your close came after it.
- R is the profit in units of the risk: +2R means twice what the stop would
  have cost, -1R a normal stop-out.

## Showing the result to the user

When you show `status`, explain it in plain words: for each entry, gestiegen
or gefallen, by how much in percent, whether the stop or the target was hit
(and on which day), and for open trades how far the price is from each. Then
the balance: how many won and lost, the hit rate, the total R. Finish with a
short "Kurz gesagt" in two to four simple sentences.

## What the journal does not know

A paper trade has no slippage, no fees, no spread, no taxes and no nerves.
Delayed free prices can be minutes old. A real stop can fill worse than the
daily low suggests. Treat the balance as a check of your ideas, not as money
you would have made. Never present it as a promise, and never use it to
place an order: this skill has no order function and trader-broker is not
part of it.

## Files

- `trader/journal.json`: the entries (id, symbol, exchange, currency, date,
  entry, stop, target, optional hold_days / exit_by, qty, note, and once
  closed by you close_date, close_price, how).
- Reads nothing else. Uses `markets.py` (a copy, identical in every skill
  that has one) for the exchange clocks, calendars and currencies.
