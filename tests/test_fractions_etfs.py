"""v2.2: the buy fee comes out of cash in the risk check, fractional shares in
the sizing and the replays (Trade Republic sells fractions), and a watchlist of
big ETFs on Xetra that the scanner and the swing replay work with. No network:
saved Yahoo charts of 2026-12-11 (tests/fixtures/trader-scanner/xetra-etfs-*,
tests/fixtures/trader-timemachine/EUNL.DE-2y1d)."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, FIX, skill_dir

size = load("trader-budget", "size")
check = load("trader-risk", "check")
tm = load("trader-timemachine", "timemachine")
scan = load("trader-scanner", "scan")

TMDIR = os.path.join(FIX, "trader-timemachine")
ETF_DAILY = os.path.join(FIX, "trader-scanner", "xetra-etfs-3mo1d-2026-12-11.json.gz")
EXAMPLE = os.path.join(skill_dir("trader-budget"), "config.example.json")
NOFILE = "/nonexistent/x.json"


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
APP_SWING = dict(AAPL_SWING, symbol="APP", entry=438.37, stop=382.30, target=550.51)
SXR8_SWING = dict(AAPL_SWING, symbol="SXR8.DE", entry=699.80, stop=673.37, target=752.66, currency="EUR",
                  exit_by="2026-12-29")


class RiskCashAfterFees(unittest.TestCase):
    ORDER = {"symbol": "AAPL", "side": "buy", "qty": "3", "type": "market", "time_in_force": "gtc",
             "order_class": "bracket", "take_profit_limit_price": "380.47", "stop_loss_stop_price": "338.17",
             "plan": {"entry": 352.27, "stop": 338.17, "target": 380.47}}
    NOW = "2026-12-11 10:30"

    def test_the_buy_fee_comes_out_of_cash(self):
        res = check.check([self.ORDER], example(), now=check.parse_now(self.NOW), fx=0.923)
        self.assertEqual(res["results"][0]["verdict"], "PASS")
        value = round(3 * 352.27 * 0.923, 2)
        self.assertAlmostEqual(res["cash_after"], round(5000 - value - 1.0, 2))
        self.assertEqual(res["fee_per_order"], 1.0)
        self.assertIn("order fees of EUR 1 each taken off", check.report(res))

    def test_no_fee_no_change(self):
        res = check.check([self.ORDER], example(fee_per_order=0), now=check.parse_now(self.NOW), fx=0.923)
        self.assertAlmostEqual(res["cash_after"], round(5000 - 3 * 352.27 * 0.923, 2))
        self.assertNotIn("order fees", check.report(res))

    def test_the_fee_can_tip_the_cash_buffer(self):
        # EUR 1,000 cash with a 10 % buffer of EUR 100: an order of exactly EUR 900 fits
        # without the fee and dips EUR 1 into the buffer with it
        cfg = example(budget=1000, max_position_pct=100, max_loss_per_trade_usd=0, min_reward_risk=0,
                      account_currency="USD")
        o = dict(self.ORDER, qty="9", plan={"entry": 100.0, "stop": 95.0, "target": 110.0},
                 take_profit_limit_price="110.00", stop_loss_stop_price="95.00")
        free = check.check([o], dict(cfg, fee_per_order=0), now=check.parse_now(self.NOW))
        self.assertEqual(free["results"][0]["verdict"], "PASS", free["results"][0]["reasons"])
        paid = check.check([o], cfg, now=check.parse_now(self.NOW))
        self.assertEqual(paid["results"][0]["verdict"], "BLOCK")
        self.assertIn("cash: leaves $99", " ".join(paid["results"][0]["reasons"]))

    def test_a_sale_pays_its_fee_too(self):
        pf = {"cash": 100.0, "positions": [{"symbol": "AAPL", "qty": 3}]}
        sell = {"symbol": "AAPL", "side": "sell", "qty": "3", "type": "market", "time_in_force": "day"}
        res = check.check([sell], example(account_currency="USD"), portfolio=pf, prices={"AAPL": 352.27},
                          now=check.parse_now(self.NOW))
        self.assertEqual(res["results"][0]["kind"], "exit")
        self.assertAlmostEqual(res["cash_after"], round(100 + 3 * 352.27 - 1.0, 2))


class FractionalSizing(unittest.TestCase):
    def test_off_by_default(self):
        s = size.size_trade(AAPL_SWING, example(), fx=0.923)
        self.assertFalse(s["fractional"])
        self.assertEqual(s["qty"], 3)

    def test_fractions_fill_the_max_loss(self):
        s = size.size_trade(AAPL_SWING, example(fractional=True), fx=0.923)
        self.assertTrue(s["fractional"])
        self.assertAlmostEqual(s["qty"], size.shares_frac(48, 14.10 * 0.923))
        self.assertGreater(s["qty"], 3)
        self.assertLessEqual(s["max_loss"], 50.0)                  # rounded down, never past the limit
        self.assertAlmostEqual(s["max_loss"], round(s["qty"] * 14.10 * 0.923 + 2, 2))
        self.assertIsNone(size.bracket_order(s))                   # a bracket takes whole shares
        self.assertIn("is a fraction", s["refusal"])

    def test_less_than_one_share(self):
        # one APP share risks EUR 51.74 > EUR 48 after fees: whole shares say no, fractions say 0.927...
        whole = size.size_trade(APP_SWING, example(), fx=0.9228)
        self.assertEqual(whole["qty"], 0)
        self.assertIn("No order", whole["refusal"])
        frac = size.size_trade(APP_SWING, example(), fx=0.9228, fractional=True)
        self.assertAlmostEqual(frac["qty"], 0.92769)
        self.assertEqual(frac["bound_by"], "max loss")

    def test_euro_etf_report(self):
        s = size.size_trade(SXR8_SWING, example(), fractional=True)
        self.assertAlmostEqual(s["qty"], 1.816118)
        text = size.plan_report(s, size.bracket_order(s))
        self.assertIn("fractional shares, 6 decimals rounded down", text)
        self.assertIn("Size: 1.816118 shares of SXR8.DE = EUR 1,270.92 at EUR 699.80", text)
        self.assertIn("1.816118 x EUR 26.43 + EUR 2 fees = EUR 50", text)

    def test_whole_result_still_gets_a_bracket(self):
        # a US stock in a dollar account where the max order allows exactly 3 shares
        cfg = example(fractional=True, max_loss_per_trade_usd=0, max_order_usd=3 * 352.27,
                      account_currency="USD", fee_per_order=0)
        s = size.size_trade(AAPL_SWING, cfg)
        self.assertEqual(size.fmt_qty(s["qty"]), "3")
        self.assertEqual(size.bracket_order(s)["qty"], "3")

    def test_helpers(self):
        self.assertEqual(size.shares_frac(10, 3), 3.333333)
        self.assertEqual(size.shares_frac(0, 3), 0.0)
        self.assertEqual(size.fmt_qty(2.5), "2.5")
        self.assertEqual(size.fmt_qty(3.0), "3")
        self.assertEqual(size.fmt_qty(0.000001), "0.000001")

    def test_cli_flags(self):
        d = os.path.join(FIX, "trader-budget")
        plan = os.path.join(d, "plan-tsla.json")
        code, out, err = run(size, ["--plan", plan, "--config", EXAMPLE, "--portfolio", NOFILE, "--fx", "0.92",
                                    "--now", "2026-10-19 10:15", "--fractional", "--whole-shares"])
        self.assertEqual(code, 1)
        self.assertIn("contradict", err)
        code, out, err = run(size, ["--plan", plan, "--config", EXAMPLE, "--portfolio", NOFILE, "--fx", "0.92",
                                    "--now", "2026-10-19 10:15", "--fractional", "--json"])
        s = json.loads(out)["sizing"]
        self.assertTrue(s["fractional"])
        self.assertNotEqual(s["qty"], int(s["qty"]))


class EtfWatchlist(unittest.TestCase):
    def test_the_list(self):
        self.assertIn("xetra-etfs", scan.INDEXES)
        syms = scan.symbols_from_file(os.path.join(scan.WATCHLISTS, "xetra-etfs.txt"))
        self.assertEqual(len(syms), 14)
        self.assertEqual(len(set(syms)), 14)
        for s in syms:
            self.assertTrue(s.endswith(".DE"), s)
            self.assertEqual(scan.markets.exchange_of(s), "XETRA")
            self.assertEqual(scan.markets.currency_of(s), "EUR")
        for core in ("EUNL.DE", "SXR8.DE", "EXSA.DE", "IS3N.DE", "SXRV.DE"):   # World, S&P 500, Stoxx 600, EM, Nasdaq
            self.assertIn(core, syms)

    def test_scanner_finds_setups_in_etfs(self):
        code, out, err = run(scan, ["daily", "--index", "xetra-etfs", "--offline", ETF_DAILY,
                                    "--now", "2026-11-24 04:00", "--no-write", "--json"])
        self.assertEqual(code, 0, err)
        doc = json.loads(out)
        self.assertEqual(doc["counts"]["scanned"], 14)
        self.assertEqual(doc["counts"]["fetched"], 14)
        hits = {h["symbol"]: h["setups"] for h in doc["hits"]}
        self.assertIn("EUNL.DE", hits)
        self.assertIn("oversold_bounce", hits["EUNL.DE"])

    def test_scanner_text_in_euros(self):
        code, out, err = run(scan, ["daily", "--index", "xetra-etfs", "--offline", ETF_DAILY,
                                    "--now", "2026-11-13 04:00", "--no-write"])
        self.assertEqual(code, 0, err)
        self.assertIn("Fetched 14 of 14 charts", out)
        self.assertIn("EXS1.DE    EUR 220.70", out)
        self.assertNotIn("$", out)

    def swing(self, *extra):
        code, out, err = run(tm, ["swing", "--symbol", "EUNL.DE", "--entry", "124.45", "--stop", "pct:3",
                                  "--target", "2R", "--offline", TMDIR, "--now", "2026-12-11 04:00",
                                  "--replays", "1000", "--macro", NOFILE, "--earnings-file", NOFILE,
                                  "--config", NOFILE] + list(extra))
        self.assertEqual(code, 0, err)
        return out

    def test_swing_replay_of_an_etf(self):
        doc = json.loads(self.swing("--json"))
        self.assertEqual(doc["data"]["instrument"], "ETF")
        self.assertEqual(doc["data"]["currency"], "EUR")
        self.assertGreaterEqual(doc["data"]["bars"], 500)
        self.assertIsNone(doc["earnings"])
        self.assertFalse(any("earnings" in w for w in doc["warnings"]))
        self.assertIsNone(doc["costs"]["fx"])                     # quoted in euros: no exchange rate
        self.assertEqual(doc["costs"]["qty"], 12)
        self.assertEqual([r["days"] for r in doc["horizons"]], [5, 10, 15])
        for r in doc["horizons"]:
            self.assertAlmostEqual(r["p_target"] + r["p_stop"] + r["p_neither"], 1.0, places=3)
        # 2026-12-17 ECB and HICP fall inside the windows (built-in dates)
        names = {e["name"] for e in tm.markets.macro_between("2026-12-12", "2027-01-07")}
        self.assertIn("ECB rate decision", names)

    def test_swing_report_and_fractions(self):
        text = self.swing("--fractional")
        self.assertIn("An ETF (a fund that holds a whole index): no earnings dates", text)
        self.assertNotIn("next earnings date unknown", text)
        self.assertIn("In EUR: 12.856568 shares", text)
        doc = json.loads(self.swing("--fractional", "--json"))
        self.assertAlmostEqual(doc["costs"]["qty"], 12.856568)
        self.assertLessEqual(doc["costs"]["max_loss"], 50.0)

    def test_trade_size_fractional(self):
        self.assertEqual(tm.trade_size(124.45, 3.73, example(), 1.0), 12)
        self.assertAlmostEqual(tm.trade_size(124.45, 3.73, example(fractional=True), 1.0), 12.868632)


if __name__ == "__main__":
    unittest.main()
