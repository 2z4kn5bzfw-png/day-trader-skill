"""trader-timemachine swing replays (5, 10, 15 trading days from daily bars).
Fixtures: real Yahoo 2y daily charts for SAP.DE, AAPL, 7203.T and ^VIX,
saved 2026-12-10 around 13:20 UTC (Xetra open, New York before the open,
Tokyo closed). Every run pins --now so the numbers never drift."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX

tm = load("trader-timemachine", "timemachine")
mk = tm.markets

DIR = os.path.join(FIX, "trader-timemachine")
NOW = "2026-12-10 08:30"                      # New York time = 13:30 UTC
NOW_UTC = datetime.datetime(2026, 12, 10, 13, 30)
NOFILE = "/nonexistent/x.json"


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = tm.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def swing(sym, stop, target="2R", *extra):
    code, out, err = run("swing", "--symbol", sym, "--stop", stop, "--target", target, "--offline", DIR,
                         "--now", NOW, "--replays", "2000", "--macro", NOFILE, "--earnings-file", NOFILE,
                         "--json", *extra)
    if code:
        raise AssertionError(err)
    return json.loads(out)


def daily(sym):
    text = tm.read_offline_daily(DIR, sym)
    return tm.parse_daily(tm.chart_result(text, sym), mk.exchange_of(sym) or "NYSE", NOW_UTC)


class Pure(unittest.TestCase):
    def test_flat_pool_never_hits(self):
        res = tm.simulate_swing([(1.0, 1.0, 1.0, 1.0)], 100, 90, 120, (5, 10), 200)
        for h in (5, 10):
            self.assertEqual((res[h]["p_target"], res[h]["p_stop"], res[h]["p_neither"]), (0, 0, 1))
            self.assertEqual(res[h]["avg_R"], 0)
            self.assertEqual(res[h]["median_close"], 100)

    def test_gap_fills_at_the_open_and_stop_beats_target(self):
        # every day gaps 15 % down: the stop fills at the open, worse than planned
        res = tm.simulate_swing([(0.85, 0.86, 0.84, 0.85)], 100, 90, 120, (5,), 50)
        self.assertEqual(res[5]["p_stop"], 1)
        self.assertEqual(res[5]["avg_R"], -1.5)
        # a day that touches both: the stop counts
        res = tm.simulate_swing([(1.0, 1.25, 0.85, 1.0)], 100, 90, 120, (5,), 50)
        self.assertEqual((res[5]["p_stop"], res[5]["avg_R"]), (1, -1))
        # a steady climb reaches the 2R target on day 4 (1.05 ** 4 > 1.20)
        res = tm.simulate_swing([(1.0, 1.05, 1.0, 1.05)], 100, 90, 120, (3, 5), 50)
        self.assertEqual(res[3]["p_neither"], 1)
        self.assertEqual((res[5]["p_target"], res[5]["avg_R"]), (1, 2))
        # the path goes on after the exit: the price range is the stock's
        self.assertGreater(res[5]["median_close"], 120)

    def test_same_seed_same_numbers(self):
        pool = [(1.0, 1.02, 0.97, 1.01), (1.0, 1.01, 0.98, 0.99), (0.99, 1.03, 0.99, 1.02)]
        a = tm.simulate_swing(pool, 100, 95, 110, (5, 10, 15), 500, seed=7)
        self.assertEqual(a, tm.simulate_swing(pool, 100, 95, 110, (5, 10, 15), 500, seed=7))
        self.assertNotEqual(a, tm.simulate_swing(pool, 100, 95, 110, (5, 10, 15), 500, seed=8))
        for h in (5, 10, 15):
            r = a[h]
            self.assertAlmostEqual(r["p_target"] + r["p_stop"] + r["p_neither"], 1, places=3)
            self.assertLessEqual(r["p5_close"], r["median_close"])
            self.assertLessEqual(r["median_close"], r["p95_close"])

    def test_verdict_thresholds(self):
        for avg, word in ((0.0, "coin flip"), (0.049, "coin flip"), (-0.049, "coin flip"), (0.05, "slight edge"),
                          (0.199, "slight edge"), (0.2, "favourable"), (-0.1, "slight drag"),
                          (-0.2, "unfavourable")):
            self.assertEqual(tm.swing_verdict({"avg_R": avg}), word, avg)

    def test_vix_scale_and_clamp(self):
        bars = [{"date": "2026-01-%02d" % (i + 1), "c": c} for i, c in enumerate((10, 20, 30, 20))]
        v = tm.vix_scale(bars)
        self.assertEqual((v["now"], v["average"], v["scale"]), (20, 20, 1.0))
        bars[-1]["c"] = 80
        self.assertEqual(tm.vix_scale(bars)["scale"], tm.VIX_CLAMP[1])
        self.assertEqual(tm.vix_scale(bars, since="2026-01-04")["scale"], 1.0)
        self.assertIsNone(tm.vix_scale([]))

    def test_scale_pool_widens_swings_keeps_drift(self):
        pool = [(1.0, 1.02, 0.98, 1.01), (1.0, 1.01, 0.97, 0.99)]
        self.assertIs(tm.scale_pool(pool, 1.0), pool)
        wide = tm.scale_pool(pool, 2.0)
        self.assertGreater(wide[0][1] - wide[0][2], pool[0][1] - pool[0][2])
        for o, h, l, c in wide:
            self.assertTrue(l <= o <= h and l <= c <= h)

    def test_parse_level(self):
        self.assertAlmostEqual(tm._parse_level("pct:5", 200), 190)
        self.assertAlmostEqual(tm._parse_level("pct:10", 200, what="--target"), 220)
        self.assertEqual(tm._parse_level("2R", 200, 10, "--target"), 220)
        self.assertEqual(tm._parse_level("185.5", 200), 185.5)
        with self.assertRaises(tm.TMError):
            tm._parse_level("two", 200)
        with self.assertRaises(tm.TMError):
            tm._parse_level("2R", 200, None, "--target")

    def test_estimate_next_earnings(self):
        dates = ["2025-10-30", "2026-01-29", "2026-04-30", "2026-07-30", "2026-10-29"]
        e = tm.estimate_next_earnings(dates, datetime.date(2026, 12, 10))
        self.assertTrue(e["estimated"])
        self.assertEqual(e["date"], "2027-01-28")
        self.assertIsNone(tm.estimate_next_earnings(["2026-10-29"], datetime.date(2026, 12, 10)))

    def test_earnings_from_a_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "earnings.json")
            with open(path, "w") as fh:
                json.dump({"SAP.DE": ["2026-10-22", "2027-01-28"]}, fh)
            e = tm.earnings_info("SAP.DE", "XETRA", None, path, datetime.date(2026, 12, 10), offline=True)
            self.assertEqual((e["date"], e["estimated"]), ("2027-01-28", False))
            self.assertEqual(tm.earnings_info("SAP.DE", "XETRA", "2027-01-27", path,
                                              datetime.date(2026, 12, 10))["basis"], "given")
            self.assertIsNone(tm.earnings_info("7203.T", "TSE", None, path, datetime.date(2026, 12, 10)))

    def test_sec_earnings_dates(self):
        pages = {"https://www.sec.gov/files/company_tickers.json":
                 json.dumps({"0": {"cik_str": 320193, "ticker": "AAPL"}}),
                 "https://data.sec.gov/submissions/CIK0000320193.json":
                 json.dumps({"filings": {"recent": {"form": ["8-K", "8-K", "10-Q", "8-K"],
                                                    "filingDate": ["2026-10-30", "2026-09-01", "2026-10-31", "2026-07-31"],
                                                    "items": ["2.02,9.01", "5.02", "", "2.02"]}}})}
        self.assertEqual(tm.sec_earnings_dates("AAPL", "x", pages.get), ["2026-07-31", "2026-10-30"])


class Daily(unittest.TestCase):
    def test_unfinished_bar_is_dropped(self):
        meta, bars = daily("SAP.DE")          # Xetra open at 14:30 Frankfurt
        self.assertEqual(bars[-1]["date"], "2026-12-09")
        self.assertGreaterEqual(len(bars), tm.SWING_MIN_BARS)
        meta, bars = daily("7203.T")          # Tokyo closed for the day
        self.assertEqual(bars[-1]["date"], "2026-12-10")

    def test_pool_and_atr(self):
        _, bars = daily("AAPL")
        pool = tm.build_daily_pool(bars)
        self.assertEqual(len(pool), len(bars) - 1)
        self.assertAlmostEqual(pool[-1][3], bars[-1]["c"] / bars[-2]["c"])
        self.assertGreater(tm.daily_atr(bars), 0)


class Swing(unittest.TestCase):
    def test_three_horizons_side_by_side(self):
        doc = swing("SAP.DE", "pct:5")
        self.assertEqual(doc["mode"], "swing")
        self.assertEqual([r["days"] for r in doc["horizons"]], [5, 10, 15])
        # exit dates on the Xetra calendar: Dec 24, 25 and 31 closed
        self.assertEqual([r["exit_by"] for r in doc["horizons"]], ["2026-12-17", "2026-12-28", "2027-01-06"])
        p = doc["plan"]
        self.assertTrue(p["entry_from"].startswith("latest price 2026-12-10"))
        self.assertAlmostEqual(p["stop"], p["entry"] * 0.95, places=3)
        self.assertAlmostEqual(p["target_r"], 2)
        self.assertEqual(doc["data"]["currency"], "EUR")
        for r in doc["horizons"]:
            self.assertAlmostEqual(r["p_target"] + r["p_stop"] + r["p_neither"], 1, places=3)
            self.assertIn(r["verdict"], ("coin flip", "slight edge", "slight drag", "favourable", "unfavourable"))
        # longer holding: more trades reach a side
        ps = [r["p_target"] + r["p_stop"] for r in doc["horizons"]]
        self.assertEqual(ps, sorted(ps))

    def test_vix_scaling(self):
        doc = swing("AAPL", "pct:4")
        v = doc["volatility"]
        self.assertEqual(v["now"], 20.73)
        self.assertAlmostEqual(doc["vol_scale"], 1.105, places=2)
        off = swing("AAPL", "pct:4", "2R", "--vix", "off")
        self.assertIsNone(off["volatility"])
        self.assertEqual(off["vol_scale"], 1.0)
        # wider swings: more trades reach a side within 5 days
        hit = lambda d: d["horizons"][0]["p_target"] + d["horizons"][0]["p_stop"]  # noqa: E731
        self.assertGreater(hit(doc), hit(off))
        given = swing("AAPL", "pct:4", "2R", "--vix", "37.52")
        self.assertEqual(given["vol_scale"], min(tm.VIX_CLAMP[1], round(37.52 / v["average"], 3)))

    def test_earnings_and_macro_warnings(self):
        doc = swing("SAP.DE", "pct:5", "2R", "--earnings", "2026-12-22", "--macro", "/nonexistent/m.json")
        inside = [r["earnings_inside"] for r in doc["horizons"]]
        self.assertEqual(inside, [False, True, True])
        self.assertEqual([(e["date"], e["kind"]) for e in doc["macro"]],
                         [("2026-12-17", "inflation"), ("2026-12-17", "rates"), ("2027-01-06", "inflation")])
        code, out, _ = run("swing", "--symbol", "SAP.DE", "--stop", "pct:5", "--target", "2R", "--offline", DIR,
                           "--now", NOW, "--replays", "500", "--earnings", "2026-12-22", "--macro", NOFILE)
        self.assertEqual(code, 0)
        self.assertIn("INSIDE the 10/15-day window(s)", out)
        self.assertIn("ECB rate decision", out)
        self.assertIn("swings scaled x1.10", out)

    def test_unknown_earnings_warns(self):
        doc = swing("7203.T", "pct:5")
        self.assertTrue(any("earnings date unknown" in w for w in doc["warnings"]))
        self.assertEqual(doc["data"]["currency"], "JPY")

    def test_one_holding_period_and_explore(self):
        doc = swing("AAPL", "pct:4", "2R", "--days", "10", "--explore")
        self.assertEqual([r["days"] for r in doc["horizons"]], [10])
        self.assertEqual(len(doc["explore"]), 5)
        pnl = [x["avg_pnl_per_share"] for x in doc["explore"]]
        self.assertEqual(pnl, sorted(pnl, reverse=True))

    def test_text_report(self):
        code, out, _ = run("swing", "--symbol", "7203.T", "--stop", "3200", "--target", "3700", "--offline", DIR,
                           "--now", NOW, "--replays", "500", "--macro", NOFILE, "--earnings-file", NOFILE)
        self.assertEqual(code, 0)
        self.assertIn("7203.T swing (long) on Tokyo Stock Exchange", out)
        self.assertIn("JPY 3,200", out)
        self.assertIn("verdict", out)
        self.assertNotIn("$", out.split("Next:")[0])

    def test_refusals(self):
        for argv, msg in ((("--symbol", "SAP.DE", "--stop", "pct:5"), "needs a stop and a target"),
                          (("--symbol", "SAP.DE", "--stop", "999", "--target", "2R"), "stop goes under"),
                          (("--symbol", "SAP.DE", "--stop", "pct:5", "--target", "100"), "target goes above"),
                          (("--symbol", "ENI.MI", "--stop", "pct:5", "--target", "2R"), "not supported"),
                          (("--symbol", "SAP.DE", "--stop", "pct:5", "--target", "2R", "--days", "90"),
                           "between 1 and 60")):
            code, _, err = run("swing", *argv, "--offline", DIR, "--now", NOW, "--replays", "100")
            self.assertEqual(code, 1, argv)
            self.assertIn(msg, err)

    def test_too_little_history(self):
        text = tm.read_offline_daily(DIR, "SAP.DE")
        res = json.loads(text)
        r = res["chart"]["result"][0]
        r["timestamp"] = r["timestamp"][-200:]
        for k in ("open", "high", "low", "close", "volume"):
            r["indicators"]["quote"][0][k] = r["indicators"]["quote"][0][k][-200:]
        plan = tm.load_swing_plan(type("A", (), {"symbol": "SAP.DE", "entry": None, "stop": "pct:5",
                                                 "target": "2R", "date": None})(), NOW_UTC)
        with self.assertRaises(tm.TMError) as cm:
            tm.swing_machine(json.dumps(res), plan, NOW_UTC, replays=10)
        self.assertIn("at least 400", str(cm.exception))

    def test_reads_a_trader_exit_swing_plan(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "plan.json")
            with open(path, "w") as fh:
                json.dump({"symbol": "SAP.DE", "side": "buy", "entry": 187.5, "stop": 178, "target": 206.5,
                           "hold_days": 10, "style": "swing", "date": "2026-12-10"}, fh)
            code, out, err = run("swing", "--plan", path, "--offline", DIR, "--now", NOW, "--replays", "300",
                                 "--macro", NOFILE, "--earnings-file", NOFILE, "--json")
            self.assertEqual(code, 0, err)
            doc = json.loads(out)
            self.assertEqual([r["days"] for r in doc["horizons"]], [10])
            self.assertEqual(doc["plan"]["entry_from"], "plan")

    def test_day_trade_replay_refuses_other_markets(self):
        code, _, err = run("run", "--symbol", "SAP.DE", "--entry", "190", "--stop", "185", "--target", "200",
                           "--entry-time", "10:15 AM", "--date", "2026-12-10", "--offline",
                           os.path.join(DIR, "TSLA-60d5m.json.gz"), "--now", "2026-12-10 12:00")
        self.assertEqual(code, 1)
        self.assertIn("swing", err)


if __name__ == "__main__":
    unittest.main()
