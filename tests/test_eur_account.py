"""v2.1: an account in euros. Exchange rates from Yahoo (EURUSD=X), EUR 1 per
order in the sizing, the risk check and the replays, the exchange rate's part
of a result, and the replays without the past trend. No network: the rates
come from saved Yahoo charts (tests/fixtures/trader-timemachine/EUR*=X-2y1d,
saved 2026-12-11) or are passed in."""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX, skill_dir

m = load("trader-alerts", "markets")
size = load("trader-budget", "size")
check = load("trader-risk", "check")
tm = load("trader-timemachine", "timemachine")
news = load("trader-news", "news")

TMDIR = os.path.join(FIX, "trader-timemachine")
NOW = "2026-12-10 08:30"
NOFILE = "/nonexistent/x.json"
EXAMPLE = os.path.join(skill_dir("trader-budget"), "config.example.json")
TSLA_PLAN = os.path.join(FIX, "trader-budget", "plan-tsla.json")
TSLA_5M = os.path.join(TMDIR, "TSLA-60d5m.json.gz")


def gz(name):
    import gzip
    with gzip.open(os.path.join(TMDIR, name), "rt") as fh:
        return fh.read()


def example(**over):
    with open(EXAMPLE) as fh:
        c = json.load(fh)
    c.update(over)
    return c


def run(mod, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = mod.main(argv)
    return code, out.getvalue(), err.getvalue()


AAPL_SWING = {"symbol": "AAPL", "side": "buy", "date": "2026-12-10", "style": "swing", "entry": 352.27,
              "stop": 338.17, "target": 380.47, "hold_days": 10, "exit_by": "2026-12-24", "currency": "USD"}
SAP_SWING = dict(AAPL_SWING, symbol="SAP.DE", entry=187.4, stop=178.03, target=206.14, currency="EUR",
                 exit_by="2026-12-28")


class Rates(unittest.TestCase):
    def test_pair_and_rate(self):
        self.assertEqual(m.fx_pair("EUR", "USD"), "EURUSD=X")
        self.assertEqual(m.fx_pair("EUR", "GBp"), "EURGBP=X")
        self.assertAlmostEqual(m.fx_rate(1.25, "USD"), 0.8)
        with self.assertRaises(m.FXError):
            m.fx_rate(0, "USD")

    def test_parse_a_saved_chart(self):
        q = m.parse_fx(gz("EURUSD=X-2y1d.json.gz"), "EURUSD=X", "USD")
        self.assertEqual(q["pair"], "EURUSD=X")
        self.assertAlmostEqual(q["rate"], 1 / q["pair_price"], places=6)
        self.assertGreater(len(q["history"]), 400)
        self.assertTrue(0.7 < q["rate"] < 1.2)
        with self.assertRaises(m.FXError):
            m.parse_fx("{}", "EURUSD=X", "USD")

    def test_fetch_uses_the_getter_and_skips_same_currency(self):
        seen = []

        def get(url):
            seen.append(url)
            return gz("EURJPY=X-2y1d.json.gz")
        q = m.fetch_fx("EUR", "JPY", get)
        self.assertIn("/EURJPY%3DX?", seen[0])
        self.assertLess(q["rate"], 0.01)
        self.assertEqual(m.fetch_fx("EUR", "EUR", get)["rate"], 1.0)
        self.assertEqual(len(seen), 1)


class Budget(unittest.TestCase):
    def test_example_config_is_in_euros_with_a_fee(self):
        c = example()
        self.assertEqual((c["account_currency"], c["fee_per_order"]), ("EUR", 1.0))
        self.assertEqual((size.DEFAULTS["account_currency"], size.DEFAULTS["fee_per_order"]), ("EUR", 1.0))

    def test_a_dollar_stock_in_a_euro_account(self):
        s = size.size_trade(AAPL_SWING, example(), today="2026-12-11", fx=0.923)
        # (EUR 50 - EUR 2 fees) / ($14.10 x 0.923 = EUR 13.01) -> 3 shares
        self.assertEqual((s["qty"], s["bound_by"]), (3, "max loss"))
        self.assertEqual(s["fees"], 2.0)
        self.assertAlmostEqual(s["max_loss"], round(3 * 14.10 * 0.923 + 2, 2))
        self.assertLessEqual(s["max_loss"], 50)
        self.assertIsNone(s["refusal"])
        self.assertEqual(size.bracket_order(s)["time_in_force"], "gtc")

    def test_exchange_rate_effect(self):
        s = size.size_trade(AAPL_SWING, example(), today="2026-12-11", fx=0.923)
        fe = {x["account_ccy_move"]: x for x in s["fx_effect"]}
        self.assertEqual(sorted(fe), [-0.05, 0.0, 0.05])
        self.assertAlmostEqual(fe[0.0]["at_target"], round(3 * (380.47 - 352.27) * 0.923 - 2, 2))
        # a stronger euro shrinks the dollar gain, a weaker one grows it
        self.assertLess(fe[0.05]["at_target"], fe[0.0]["at_target"])
        self.assertGreater(fe[-0.05]["at_target"], fe[0.0]["at_target"])
        text = size.plan_report(s, size.bracket_order(s))
        self.assertIn("EUR 5 % stronger", text)
        self.assertIn("Order fee EUR 1 on the buy and EUR 1 on the sell", text)
        self.assertNotIn("$50", text)

    def test_a_euro_stock_needs_no_rate(self):
        s = size.size_trade(SAP_SWING, example(), today="2026-12-11")
        # (EUR 50 - EUR 2) / EUR 9.37 -> 5 shares; without the fees it would be 5 too, so check the loss
        self.assertEqual(s["qty"], 5)
        self.assertEqual(s["max_loss"], round(5 * 9.37 + 2, 2))
        self.assertEqual(s["fx_effect"], [])
        self.assertTrue(s["refusal"].startswith("sized only"))

    def test_fees_can_cost_a_share(self):
        p = dict(SAP_SWING, entry=100.0, stop=90.0, target=120.0)
        self.assertEqual(size.size_trade(p, example(fee_per_order=0), today="2026-12-11")["qty"], 5)
        self.assertEqual(size.size_trade(p, example(), today="2026-12-11")["qty"], 4)

    def test_fees_bigger_than_the_max_loss(self):
        s = size.size_trade(SAP_SWING, example(max_loss_per_trade_usd=2), today="2026-12-11")
        self.assertEqual(s["qty"], 0)
        self.assertIn("plus EUR 2 fees", s["refusal"])

    def test_the_cli_fetches_the_rate(self):
        d = tempfile.mkdtemp()
        try:
            plan = os.path.join(d, "plan.json")
            with open(plan, "w") as fh:
                json.dump(AAPL_SWING, fh)
            orig = size.markets.fetch_fx
            size.markets.fetch_fx = lambda acct, cur: {"rate": 0.92, "pair": "EURUSD=X", "pair_price": 1.087,
                                                       "time": "2026-12-11T09:00:00Z"}
            try:
                code, out, err = run(size, ["--plan", plan, "--config", EXAMPLE, "--portfolio", NOFILE,
                                            "--now", "2026-12-11 10:00"])
            finally:
                size.markets.fetch_fx = orig
            self.assertEqual(code, 0, err)
            self.assertIn("Exchange rate from Yahoo: EURUSD=X 1.087", out)
            self.assertIn("EUR 50", out)
            code, out, err = run(size, ["--plan", plan, "--config", EXAMPLE, "--portfolio", NOFILE,
                                        "--now", "2026-12-11 10:00", "--fx", "0.95", "--json"])
            self.assertEqual(json.loads(out)["sizing"]["fx"], 0.95)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_weights_mode_in_euros(self):
        rows = size.parse_weights({"AAPL": 50, "KO": 50})
        c = example(fractional=True, max_position_pct=60)
        prices = {"AAPL": 340.0 * 0.9, "KO": 90.0 * 0.9}
        r = size.size(rows, c, 1000, prices)
        r["fx"] = 0.9
        self.assertEqual(r["account_currency"], "EUR")
        orders = size.orders_from(r)
        aapl = [o for o in orders if o["symbol"] == "AAPL"][0]
        eur = [p for p in r["positions"] if p["ticker"] == "AAPL"][0]["dollars"]
        self.assertEqual(aapl["notional"], size._num(eur / 0.9))   # the broker gets dollars
        self.assertIn("EUR", size.report(r, orders))


class Risk(unittest.TestCase):
    ORDER = {"symbol": "AAPL", "side": "buy", "qty": "3", "type": "market", "time_in_force": "gtc",
             "order_class": "bracket", "take_profit_limit_price": "380.47", "stop_loss_stop_price": "338.17",
             "plan": {"entry": 352.27, "stop": 338.17, "target": 380.47}}

    def test_needs_a_rate(self):
        with self.assertRaises(check.RiskError) as cm:
            check.check([self.ORDER], example(), now=check.parse_now("2026-12-11 10:30"))
        self.assertIn("EURUSD=X", str(cm.exception))

    def test_limits_in_euros_with_fees(self):
        res = check.check([self.ORDER], example(), now=check.parse_now("2026-12-11 10:30"), fx=0.923)
        r = res["results"][0]
        self.assertEqual(r["verdict"], "PASS", r["reasons"])
        self.assertAlmostEqual(r["max_loss"], round(3 * 14.10 * 0.923 + 2, 2))
        self.assertAlmostEqual(r["value"], round(3 * 352.27 * 0.923, 2))
        self.assertAlmostEqual(r["value_usd"], round(3 * 352.27, 2))
        text = check.report(res)
        self.assertIn("max loss EUR 41.04 (limit EUR 50)", text)
        self.assertIn("EUR per 1 USD", text)

    def test_too_big_in_euros(self):
        o = dict(self.ORDER, qty="4")
        res = check.check([o], example(), now=check.parse_now("2026-12-11 10:30"), fx=0.923)
        self.assertEqual(res["results"][0]["verdict"], "BLOCK")
        self.assertIn("+ EUR 2 fees", " ".join(res["results"][0]["reasons"]))


class Replays(unittest.TestCase):
    def test_trade_size_like_the_budget(self):
        c = dict(tm.COST_DEFAULTS)
        self.assertEqual(tm.trade_size(352.27, 14.10, c, 0.923), 3)
        self.assertEqual(tm.trade_size(187.4, 9.37, c, 1.0), 5)
        self.assertEqual(tm.trade_size(187.4, 9.37, dict(c, max_loss_per_trade_usd=2), 1.0), 0)

    def test_detrend(self):
        pool = [(1.0, 1.02, 0.99, 1.01), (1.0, 1.03, 0.99, 1.02)]
        flat = tm.detrend(pool)
        self.assertAlmostEqual(tm.drift_of(flat), 0, places=12)
        self.assertGreater(tm.drift_of(pool), 0)
        res = tm.simulate_swing(flat, 100, 90, 120, (5,), 200)
        self.assertLess(abs(res[5]["median_close"] - 100), 3)

    def test_costs_and_exchange_rate_in_the_replays(self):
        pool = [(1.0, 1.01, 0.99, 1.0)]
        cost = {"qty": 10, "unit": 0.9, "fees": 2.0}
        flat = tm.simulate_swing(pool, 100, 90, 120, (5,), 100, cost=cost)
        a = flat[5]["account"]
        self.assertEqual((a["avg"], a["fx_part"], a["fees"]), (-2.0, 0.0, 2.0))
        self.assertEqual(a["avg_R"], round(-2.0 / (10 * 0.9 * 10 + 2), 3))
        # the dollar gains 1 % a day against the euro: the same flat stock earns in euros
        up = tm.simulate_swing(pool, 100, 90, 120, (5,), 100, fx_pool=[1.01], cost=cost)[5]["account"]
        self.assertAlmostEqual(up["fx_part"], round(10 * 0.9 * 100 * (1.01 ** 5 - 1), 2), places=1)
        self.assertGreater(up["avg"], 0)
        # the per-share numbers do not change with costs or the exchange rate
        self.assertEqual(flat[5]["avg_R"], tm.simulate_swing(pool, 100, 90, 120, (5,), 100)[5]["avg_R"])

    def test_fx_pool_lines_up_by_date(self):
        bars = [{"date": d} for d in ("2026-12-07", "2026-12-08", "2026-12-09")]
        hist = [("2026-12-07", 0.90), ("2026-12-09", 0.99)]
        self.assertEqual([round(x, 4) for x in tm.fx_pool_for(bars, hist)], [1.0, 1.1])
        self.assertIsNone(tm.fx_pool_for(bars, []))

    def swing(self, sym, stop, *extra):
        code, out, err = run(tm, ["swing", "--symbol", sym, "--stop", stop, "--target", "2R", "--offline", TMDIR,
                                  "--now", NOW, "--replays", "1000", "--macro", NOFILE, "--earnings-file", NOFILE,
                                  "--config", NOFILE, "--json"] + list(extra))
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_swing_in_euros_with_the_dollar(self):
        doc = self.swing("AAPL", "pct:4")
        c = doc["costs"]
        self.assertEqual((c["account_currency"], c["pair"], c["qty"], c["fees"]), ("EUR", "EURUSD=X", 3, 2.0))
        for r in doc["horizons"]:
            a = r["account"]
            self.assertAlmostEqual(a["avg"], a["avg_without_fx"] + a["fx_part"], places=1)
            self.assertIn("no_trend", r)
            self.assertAlmostEqual(r["trend_part_R"], r["avg_R"] - r["no_trend"]["avg_R"], places=3)
        # AAPL climbed in the drawn days: taking the trend out lowers the average R
        self.assertTrue(all(r["trend_part_R"] > 0 for r in doc["horizons"]))
        self.assertGreater(doc["trend"]["yearly_pct"], 0)

    def test_swing_euro_stock_has_no_fx_part(self):
        doc = self.swing("SAP.DE", "pct:5")
        self.assertIsNone(doc["costs"]["fx"])
        for r in doc["horizons"]:
            self.assertEqual(r["account"]["fx_part"], 0.0)
        self.assertLess(doc["trend"]["yearly_pct"], 0)           # SAP slid in the drawn days
        self.assertTrue(all(r["trend_part_R"] < 0 for r in doc["horizons"]))

    def test_swing_qty_fee_and_report(self):
        doc = self.swing("7203.T", "pct:5", "--qty", "100", "--fee", "0")
        self.assertEqual((doc["costs"]["qty"], doc["costs"]["fees"]), (100, 0.0))
        code, out, _ = run(tm, ["swing", "--symbol", "7203.T", "--stop", "pct:5", "--target", "2R", "--offline", TMDIR,
                                "--now", NOW, "--replays", "500", "--macro", NOFILE, "--earnings-file", NOFILE,
                                "--config", NOFILE])
        for line in ("without trend: avg R", "trend's part", "in EUR after fees", "of that FX", "verdict, no trend",
                     "EURJPY=X"):
            self.assertIn(line, out)

    def test_swing_without_a_rate(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("AAPL-2y1d.json.gz", "^VIX-2y1d.json.gz"):
                shutil.copy(os.path.join(TMDIR, name), d)
            code, out, err = run(tm, ["swing", "--symbol", "AAPL", "--stop", "pct:4", "--target", "2R", "--offline", d,
                                      "--now", NOW, "--replays", "300", "--macro", NOFILE, "--earnings-file", NOFILE,
                                      "--config", NOFILE, "--json"])
            doc = json.loads(out)
            self.assertIsNone(doc["costs"])
            self.assertTrue(any("EURUSD=X" in w for w in doc["warnings"]))
            self.assertNotIn("account", doc["horizons"][0])

    def test_intraday_costs_and_no_trend(self):
        code, out, err = run(tm, ["run", "--plan", TSLA_PLAN, "--offline", TSLA_5M, "--now", "2026-10-19 10:15",
                                  "--config", NOFILE, "--fx", "0.92", "--json"])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        c = doc["costs"]
        self.assertEqual((c["qty"], c["fees"]), (8, 2.0))
        self.assertAlmostEqual(c["fees_R"], round(2 / (8 * 5.86 * 0.92), 3))
        self.assertAlmostEqual(c["avg_R_after_fees"], round(doc["mc"]["avg_R"] - c["fees_R"], 3), places=3)
        self.assertIn("no_trend", doc["mc"])
        code, text, _ = run(tm, ["run", "--plan", TSLA_PLAN, "--offline", TSLA_5M, "--now", "2026-10-19 10:15",
                                 "--config", NOFILE])
        self.assertIn("Without the past trend", text)
        self.assertIn("no EURUSD=X rate", text)        # offline, no --fx: said, not guessed
        self.assertNotIn("profit", text)


class Macro(unittest.TestCase):
    def test_news_says_us_cpi_is_missing(self):
        import datetime
        now = datetime.datetime(2026, 12, 16, 14, 0)
        lines = news.render_macro(news.macro_window(["AAPL", "SAP.DE"], now, 14, NOFILE), now)
        self.assertIn("US CPI dates are not built in", lines[-1])
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "macro.json")
            with open(path, "w") as fh:
                json.dump({"events": [{"date": "2027-01-13", "name": "US CPI", "region": "US", "kind": "inflation"}]},
                          fh)
            lines = news.render_macro(news.macro_window(["AAPL"], now, 30, path), now)
            self.assertNotIn("not built in", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
