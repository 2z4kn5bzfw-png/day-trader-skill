"""markets.py: tickers, clocks, calendars and macro dates for NYSE/Nasdaq,
Xetra, Euronext, London and Tokyo. One file, copied into every skill that
needs it; the copies must stay identical."""

import datetime
import json
import os
import tempfile
import unittest

from _load import load, skill_dir

m = load("trader-alerts", "markets")

D = datetime.date
DT = datetime.datetime
COPIES = ("trader-alerts", "trader-timemachine", "trader-exit", "trader-news", "trader-scanner",
          "trader-entry", "trader-budget", "trader-journal")


class Copies(unittest.TestCase):
    def test_every_copy_is_identical(self):
        with open(os.path.join(skill_dir("trader-alerts"), "markets.py"), "rb") as fh:
            ref = fh.read()
        for folder in COPIES:
            with open(os.path.join(skill_dir(folder), "markets.py"), "rb") as fh:
                self.assertEqual(fh.read(), ref, "%s/markets.py differs from trader-alerts'" % folder)

    def test_broker_has_no_copy(self):
        self.assertFalse(os.path.exists(os.path.join(skill_dir("trader-broker"), "markets.py")))


class Tickers(unittest.TestCase):
    def test_exchange_by_suffix(self):
        self.assertEqual(m.exchange_of("AAPL"), "NYSE")
        self.assertEqual(m.exchange_of("BRK.B"), "NYSE")
        self.assertEqual(m.exchange_of("sap.de"), "XETRA")
        self.assertEqual(m.exchange_of("AIR.PA"), "EURONEXT")
        self.assertEqual(m.exchange_of("ASML.AS"), "EURONEXT")
        self.assertEqual(m.exchange_of("VOD.L"), "LSE")
        self.assertEqual(m.exchange_of("7203.T"), "TSE")
        self.assertIsNone(m.exchange_of("ENI.MI"))

    def test_yahoo_symbol_keeps_exchange_suffixes(self):
        # the old alerts.py turned every dot into a dash: SAP.DE became SAP-DE
        self.assertEqual(m.yahoo_symbol("SAP.DE"), "SAP.DE")
        self.assertEqual(m.yahoo_symbol("7203.t"), "7203.T")
        self.assertEqual(m.yahoo_symbol("VOD.L"), "VOD.L")
        self.assertEqual(m.yahoo_symbol("BRK.B"), "BRK-B")
        self.assertEqual(m.yahoo_symbol("AAPL"), "AAPL")

    def test_currency_and_money(self):
        self.assertEqual(m.currency_of("SAP.DE"), "EUR")
        self.assertEqual(m.currency_of("VOD.L"), "GBp")
        self.assertEqual(m.money(364.18), "$364.18")
        self.assertEqual(m.money(230, "EUR"), "EUR 230.00")
        self.assertEqual(m.money(3373, "JPY"), "JPY 3,373")
        self.assertEqual(m.money(512.4, "GBp"), "GBp 512.40")

    def test_resolve(self):
        self.assertEqual(m.resolve("tokyo"), "TSE")
        self.assertEqual(m.resolve("Xetra"), "XETRA")
        with self.assertRaises(m.MarketError):
            m.resolve("mars")


class Clocks(unittest.TestCase):
    def test_summer_and_winter_time(self):
        self.assertEqual(m.utc_offset("XETRA", DT(2026, 7, 1, 12)), 2)
        self.assertEqual(m.utc_offset("XETRA", DT(2026, 12, 10, 12)), 1)
        self.assertEqual(m.utc_offset("LSE", DT(2026, 12, 10, 12)), 0)
        self.assertEqual(m.utc_offset("TSE", DT(2026, 7, 1, 12)), 9)
        # Europe switches back on Oct 25 2026, New York only on Nov 1
        self.assertEqual(m.utc_offset("XETRA", DT(2026, 10, 28, 12)), 1)
        self.assertEqual(m.utc_offset("NYSE", DT(2026, 10, 28, 12)), -4)

    def test_local_round_trip(self):
        local = DT(2026, 12, 10, 9, 0)
        utc = m.local_to_utc("XETRA", local)
        self.assertEqual(utc, DT(2026, 12, 10, 8, 0))
        self.assertEqual(m.to_local("XETRA", utc), local)
        self.assertEqual(m.local_to_utc("TSE", DT(2026, 12, 10, 9, 0)), DT(2026, 12, 10, 0, 0))


class Calendars(unittest.TestCase):
    def test_holidays(self):
        self.assertFalse(m.trading_day("TSE", D(2026, 9, 22))[0])       # Silver Week
        self.assertIn("holiday", m.trading_day("LSE", D(2026, 12, 28))[1])  # Boxing Day, substitute
        self.assertFalse(m.trading_day("XETRA", D(2026, 12, 24))[0])
        self.assertTrue(m.trading_day("NYSE", D(2026, 12, 24))[0])
        self.assertEqual(m.trading_day("XETRA", D(2026, 12, 12)), (False, "weekend"))

    def test_half_days(self):
        self.assertEqual(m.session("EURONEXT", D(2026, 12, 24))[1], datetime.time(14, 5))
        self.assertEqual(m.session("LSE", D(2026, 12, 31))[1], datetime.time(12, 30))
        self.assertEqual(m.session("NYSE", D(2026, 12, 24))[1], datetime.time(13, 0))
        self.assertIsNone(m.session("XETRA", D(2026, 12, 31)))

    def test_add_trading_days_skips_holidays(self):
        # Dec 10 + 10 Xetra days: Dec 24, 25 closed
        self.assertEqual(m.add_trading_days("XETRA", D(2026, 12, 10), 10), D(2026, 12, 28))
        self.assertEqual(m.add_trading_days("NYSE", D(2026, 12, 10), 10), D(2026, 12, 24))
        self.assertEqual(m.add_trading_days("TSE", D(2026, 12, 29), 2), D(2027, 1, 4))
        self.assertEqual(m.trading_days_between("XETRA", D(2026, 12, 10), D(2026, 12, 28)), 10)

    def test_tokyo_lunch_break(self):
        st = m.market_status("TSE", DT(2026, 12, 10, 3, 0))   # 12:00 Tokyo
        self.assertFalse(st["open"])
        self.assertIn("lunch", st["reason"])
        self.assertTrue(m.market_status("TSE", DT(2026, 12, 10, 4, 0))["open"])  # 13:00

    def test_market_status_next_open(self):
        st = m.market_status("XETRA", DT(2026, 12, 23, 17, 0))  # 18:00 Frankfurt, then Christmas
        self.assertFalse(st["open"])
        self.assertEqual(st["reason"], "after the close")
        self.assertEqual(st["next_open"], "2026-12-28 09:00")
        st = m.market_status("LSE", DT(2026, 12, 10, 7, 30))
        self.assertEqual(st["reason"], "before the open")
        self.assertEqual(st["next_open"], "2026-12-10 08:00")


class Macro(unittest.TestCase):
    def test_built_in_dates(self):
        ev = m.macro_between("2026-12-10", "2026-12-31")
        self.assertEqual([(e["date"], e["time"], e["kind"]) for e in ev],
                         [("2026-12-17", "11:00", "inflation"), ("2026-12-17", "14:15", "rates")])
        self.assertEqual(len(m.macro_between("2027-01-01", "2027-12-31", regions=("US",))), 8)

    def test_euro_inflation_dates(self):
        ev = [e for e in m.MACRO_EVENTS if e["kind"] == "inflation"]
        self.assertEqual(len(ev), 25)
        self.assertTrue(all(e["region"] == "EU" and e["time"] == "11:00" for e in ev))
        flash = [e["date"] for e in ev if "flash" in e["name"]]
        self.assertEqual(flash[:2], ["2027-01-06", "2027-02-02"])
        self.assertIn("2027-01-19", [e["date"] for e in ev if "final" in e["name"]])

    def test_regions(self):
        self.assertEqual(m.regions_for("AAPL"), ("US",))
        self.assertEqual(m.regions_for("SAP.DE"), ("US", "EU"))
        self.assertIn("JP", m.regions_for("7203.T"))

    def test_user_dates_are_merged(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "macro.json")
            with open(path, "w") as fh:
                json.dump({"events": [{"date": "2026-12-15", "name": "US CPI", "region": "US",
                                       "kind": "inflation", "time": "08:30"}]}, fh)
            ev = m.load_macro(path)
            got = m.macro_between("2026-12-10", "2026-12-20", ev)
            self.assertEqual([e["name"] for e in got], ["US CPI", "Euro-area inflation (HICP), final",
                                                        "ECB rate decision"])
            self.assertEqual(got[0]["source"], path)
            with open(path, "w") as fh:
                json.dump({"events": [{"date": "15.12.2026", "name": "x"}]}, fh)
            with self.assertRaises(m.MarketError):
                m.load_macro(path)

    def test_missing_file_is_fine(self):
        self.assertEqual(len(m.load_macro("/nonexistent/macro.json")), len(m.MACRO_EVENTS))


if __name__ == "__main__":
    unittest.main()
