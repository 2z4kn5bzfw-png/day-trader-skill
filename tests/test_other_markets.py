"""Swing plans and non-US exchanges across the skills: trader-exit, trader-budget,
trader-alerts, trader-scanner, trader-news and trader-entry. No network."""

import datetime
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX, skill_dir

exitp = load("trader-exit", "exit")
size = load("trader-budget", "size")
alerts = load("trader-alerts", "alerts")
scan = load("trader-scanner", "scan")
news = load("trader-news", "news")
entry = load("trader-entry", "entry")

DT = datetime.datetime
D = datetime.date
NOFILE = "/nonexistent/config.json"
WALL = os.path.join(FIX, "trader-scanner", "wall5m-2026-10-19.json.gz")


def run(mod, argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = mod.main(argv)
    return code, out.getvalue(), err.getvalue()


def budget_cfg(**over):
    with open(os.path.join(FIX, "trader-budget", "config-usd.json")) as fh:   # a dollar account
        c = json.load(fh)
    c.update(over)
    return c


SAP_SWING = {"created_by": "trader-exit", "symbol": "SAP.DE", "side": "buy", "date": "2026-12-10", "style": "swing",
             "setup": "swing", "entry": 230.0, "stop": 220.0, "target": 250.0, "hold_days": 10,
             "exit_by": "2026-12-28", "market": "XETRA", "currency": "EUR", "flat_by": None}


class ExitSwing(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def plan(self, *args):
        path = os.path.join(self.dir, "plan.json")
        code, out, err = run(exitp, ["plan", "--config", NOFILE, "--write", path] + list(args))
        self.assertEqual(code, 0, err)
        with open(path) as fh:
            return json.load(fh), out

    def test_swing_plan_on_xetra(self):
        p, out = self.plan("--symbol", "SAP.DE", "--entry", "230", "--stop", "price:220", "--hold-days", "10",
                           "--date", "2026-12-10", "--now", "2026-12-10 04:00")
        self.assertEqual((p["style"], p["interval"], p["flat_by"]), ("swing", "1d", None))
        self.assertEqual((p["hold_days"], p["exit_by"], p["market"], p["currency"]), (10, "2026-12-28", "XETRA", "EUR"))
        self.assertEqual((p["stop"], p["target"], p["target_r"]), (220.0, 250.0, 2.0))
        self.assertIn("EUR 220.00", out)
        self.assertNotIn("$", out)
        self.assertIn("Held overnight", out)

    def test_swing_plan_on_tokyo_pct_stop(self):
        p, _ = self.plan("--symbol", "7203.T", "--entry", "3373", "--stop", "pct:5", "--target", "1.5R",
                         "--hold-days", "15", "--date", "2026-12-10", "--now", "2026-12-10 04:00")
        self.assertEqual((p["market"], p["currency"], p["exit_by"]), ("TSE", "JPY", "2027-01-04"))
        self.assertLess(p["stop"], 3373)
        self.assertEqual(p["target_r"], 1.5)

    def test_swing_refusals(self):
        for args, msg in ((["--stop", "or-mid"], "no opening range"), (["--stop", "pct:5", "--hold-days", "0"], "1 to"),
                          (["--stop", "pct:5", "--side", "sell"], "longs only")):
            argv = ["plan", "--config", NOFILE, "--symbol", "SAP.DE", "--entry", "230", "--hold-days", "10",
                    "--now", "2026-12-10 04:00"] + args
            code, _, err = run(exitp, argv)
            self.assertEqual(code, 1, args)
            self.assertIn(msg, err)

    def test_local_flat_by(self):
        self.assertEqual(exitp.local_flat_by("XETRA", D(2026, 12, 10), None, None)[0], "17:25")
        self.assertEqual(exitp.local_flat_by("TSE", D(2026, 12, 10), None, None)[0], "15:25")
        self.assertEqual(exitp.local_flat_by("EURONEXT", D(2026, 12, 24), None, None)[0], "14:00")
        with self.assertRaises(exitp.PlanError):
            exitp.local_flat_by("XETRA", D(2026, 12, 24), None, None)
        with self.assertRaises(exitp.PlanError):
            exitp.local_flat_by("LSE", D(2026, 12, 10), "16:30", None)


class BudgetSwing(unittest.TestCase):
    def test_needs_an_exchange_rate(self):
        with self.assertRaises(size.SizeError) as cm:
            size.size_trade(SAP_SWING, budget_cfg(), today="2026-12-15")
        self.assertIn("--fx", str(cm.exception))

    def test_sized_in_dollars_but_no_order(self):
        s = size.size_trade(SAP_SWING, budget_cfg(), today="2026-12-15", fx=1.08)
        # EUR 10 risk a share = $10.80; $50 max loss -> 4 shares
        self.assertEqual((s["qty"], s["bound_by"]), (4, "max loss"))
        self.assertEqual(s["max_loss"], 43.2)
        self.assertEqual((s["swing"], s["currency"], s["fx"], s["flat_by"]), (True, "EUR", 1.08, None))
        self.assertTrue(s["refusal"].startswith("sized only"))
        self.assertIsNone(size.bracket_order(s))

    def test_pence_are_divided_by_100(self):
        p = dict(SAP_SWING, symbol="VOD.L", currency="GBp", market="LSE", entry=100.0, stop=90.0, target=120.0)
        s = size.size_trade(p, budget_cfg(), today="2026-12-15", fx=1.25)
        # 10 pence = GBP 0.10 = $0.125 a share -> 400 shares by max loss (not 416 from a rounded $0.12)
        self.assertEqual((s["qty"], s["bound_by"]), (400, "max loss"))
        self.assertLessEqual(s["max_loss"], 50)

    def test_us_swing_order_is_good_till_cancelled(self):
        p = dict(SAP_SWING, symbol="AAPL", currency="USD", market="NYSE", entry=350.0, stop=340.0, target=370.0)
        s = size.size_trade(p, budget_cfg(), today="2026-12-15")
        self.assertIsNone(s["refusal"])
        o = size.bracket_order(s)
        self.assertEqual(o["time_in_force"], "gtc")
        self.assertEqual(o["qty"], "5")

    def test_expired_swing_plan(self):
        with self.assertRaises(size.SizeError) as cm:
            size.size_trade(dict(SAP_SWING, symbol="AAPL", currency="USD"), budget_cfg(), today="2027-01-04")
        self.assertIn("ran until 2026-12-28", str(cm.exception))


class AlertsMarkets(unittest.TestCase):
    def test_urls(self):
        self.assertIn("/SAP.DE?", alerts.yahoo_url("SAP.DE"))
        self.assertIn("/BRK-B?", alerts.yahoo_url("BRK.B"))
        with self.assertRaises(alerts.AlertError):
            alerts.stooq_url("SAP.DE")

    def test_swing_plan_gives_stop_and_target_only(self):
        rules = alerts.rules_from_plan(SAP_SWING)
        self.assertEqual([r["type"] for r in rules], ["stop", "target"])

    def test_non_us_day_plan_flat_by_on_its_own_clock(self):
        p = dict(SAP_SWING, style=None, hold_days=None, flat_by="17:25")
        rules = alerts.rules_from_plan(p)
        self.assertEqual(rules[-1]["market"], "XETRA")
        self.assertEqual(rules[-1]["at"], "17:25")
        self.assertEqual(alerts.rule_market(rules[-1]), "XETRA")
        self.assertEqual(alerts.rule_market({"symbol": "7203.T", "type": "above", "price": 1}), "TSE")
        self.assertEqual(alerts.rule_market({"symbol": "AAPL", "type": "above", "price": 1}), "NYSE")

    def test_non_us_price_message_in_euro(self):
        now = DT(2026, 12, 10, 10, 0)  # 11:00 Frankfurt
        rules = [{"id": "sap-stop", "symbol": "SAP.DE", "type": "stop", "price": 220}]
        q = {"SAP.DE": {"price": 219.5, "currency": "EUR"}}
        rings, st = alerts.evaluate(rules, q, alerts.market_status(now), {}, now)
        self.assertEqual(len(rings), 1)
        self.assertIn("SAP.DE is EUR 219.50", rings[0]["message"])
        self.assertIn("stop EUR 220.00", rings[0]["message"])
        rings, _ = alerts.evaluate(rules, q, alerts.market_status(now), st, now)
        self.assertEqual(rings, [])

    def test_opening_bell_in_frankfurt(self):
        rules = [{"id": "bell", "type": "opening_bell", "market": "XETRA"}]
        before = DT(2026, 12, 10, 7, 59)
        rings, _ = alerts.evaluate(rules, {}, alerts.market_status(before), {}, before)
        self.assertEqual(rings, [])
        at = DT(2026, 12, 10, 8, 0)    # 09:00 Frankfurt, 03:00 New York
        rings, _ = alerts.evaluate(rules, {}, alerts.market_status(at), {}, at)
        self.assertEqual(len(rings), 1)
        self.assertIn("Xetra", rings[0]["message"])

    def test_bad_market(self):
        with self.assertRaises(alerts.AlertError):
            alerts.validate({"id": "x", "type": "opening_bell", "market": "mars"})


class ScannerMarkets(unittest.TestCase):
    def test_index_watchlists(self):
        for name, n in (("dax40", 40), ("mdax", 50), ("eurostoxx50", 50), ("nikkei225", 225)):
            syms = scan.symbols_from_file(os.path.join(scan.WATCHLISTS, name + ".txt"))
            self.assertEqual(len(syms), n, name)
            self.assertEqual(len(set(syms)), n, name)
            for s in syms:  # Euro Stoxx 50 also lists Brussels, Milan, Madrid, Helsinki, Dublin
                self.assertTrue(scan.markets.exchange_of(s) or scan.markets.suffix(s) in scan.markets.OTHER_SUFFIXES, s)
        self.assertIn("SAP.DE", scan.symbols_from_file(os.path.join(scan.WATCHLISTS, "dax40.txt")))
        self.assertIn("7203.T", scan.symbols_from_file(os.path.join(scan.WATCHLISTS, "nikkei225.txt")))

    def test_to_yahoo_keeps_suffix(self):
        self.assertEqual(scan.to_yahoo("SAP.DE"), "SAP.DE")
        self.assertEqual(scan.to_yahoo("BRK.B"), "BRK-B")

    def test_daily_closes_on_tokyo_dates(self):
        # bars stamped 09:00 Tokyo (00:00 UTC) on Dec 9 and Dec 10
        t = [int((DT(2026, 12, d, 0, 0) - DT(1970, 1, 1)).total_seconds()) for d in (9, 10)]
        series = {"t": t, "c": [3340.0, 3373.0]}
        lunch = scan.daily_closes(series, DT(2026, 12, 10, 3, 0), "7203.T")   # 12:00 Tokyo
        self.assertEqual(lunch, [(D(2026, 12, 9), 3340.0)])
        done = scan.daily_closes(series, DT(2026, 12, 10, 7, 0), "7203.T")    # 16:00 Tokyo
        self.assertEqual(done[-1], (D(2026, 12, 10), 3373.0))
        # the same stamps read as New York dates would fall on the evening before
        self.assertEqual(scan.daily_closes(series, DT(2026, 12, 10, 7, 0))[0][0], D(2026, 12, 8))

    def test_orb_refuses_other_exchanges(self):
        code, _, err = run(scan, ["orb", "--offline", WALL, "--now", "2026-10-19 10:15", "--symbols", "SAP.DE,TSLA",
                                  "--no-write"])
        self.assertEqual(code, 1)
        self.assertIn("NYSE session only", err)


class NewsMacro(unittest.TestCase):
    def test_macro_window_by_region(self):
        now = DT(2026, 12, 10, 14, 0)
        self.assertEqual(news.macro_window(["AAPL"], now, 14, NOFILE), [])
        ev = news.macro_window(["SAP.DE"], now, 14, NOFILE)
        self.assertEqual([e["name"] for e in ev], ["Euro-area inflation (HICP), final", "ECB rate decision"])
        self.assertEqual(len(news.macro_window(["AAPL"], now, 60, NOFILE)), 1)  # Fed 2027-01-27

    def test_render_macro(self):
        now = DT(2026, 12, 16, 14, 0)
        lines = news.render_macro(news.macro_window(["SAP.DE"], now, 14, NOFILE), now)
        self.assertIn("Euro-area inflation (HICP), final", lines[1])
        self.assertIn("ECB rate decision", lines[2])
        self.assertIn("tomorrow", lines[2])
        self.assertIn("US CPI dates are not built in", lines[-1])
        self.assertIn("nothing", news.render_macro([], now)[1])

    def test_yahoo_symbol(self):
        self.assertEqual(news.yahoo_symbol("SAP.DE"), "SAP.DE")
        self.assertEqual(news.yahoo_symbol("BRK.B"), "BRK-B")


class EntryRefusesOtherMarkets(unittest.TestCase):
    def test_us_only(self):
        entry.us_only("TSLA")
        with self.assertRaises(entry.EntryError) as cm:
            entry.us_only("SAP.DE")
        self.assertIn("--hold-days", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
