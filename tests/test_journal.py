"""trader-journal: paper trades checked against daily bars. Synthetic charts
keep every case exact; the commands run on a temporary journal file."""

import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load

j = load("trader-journal", "journal")
mk = j.markets

D = datetime.date
DT = datetime.datetime
# 2026-12-30 18:00 UTC: Xetra closed for the day (19:00 Frankfurt)
AFTER = DT(2026, 12, 30, 18, 0)


def bar(d, o, h, l, c):
    return {"date": d, "o": o, "h": h, "l": l, "c": c}


def chart(bars, price=None):
    return {"bars": bars, "price": price, "price_time": None, "currency": "EUR"}


def sap(doc=None, hold=None, qty=None):
    doc = doc or {"entries": []}
    return j.add_entry(doc, "sap.de", 230, 220, 250, D(2026, 12, 10), hold, qty)


class Add(unittest.TestCase):
    def test_entry_fields(self):
        e = sap(hold=10, qty=5)
        self.assertEqual((e["id"], e["symbol"], e["exchange"], e["currency"]), (1, "SAP.DE", "XETRA", "EUR"))
        self.assertEqual(e["risk_per_share"], 10)
        self.assertEqual(e["reward_risk"], 2.0)
        self.assertEqual(e["exit_by"], "2026-12-28")  # Xetra is closed Dec 24 and 25
        self.assertEqual(e["qty"], 5)

    def test_ids_count_up(self):
        doc = {"entries": []}
        sap(doc)
        self.assertEqual(j.add_entry(doc, "7203.T", 3300, 3200, 3500, D(2026, 12, 10))["id"], 2)

    def test_refusals(self):
        doc = {"entries": []}
        for args in (("SAP.DE", 230, 240, 250), ("SAP.DE", 230, 220, 225), ("ENI.MI", 10, 9, 12),
                     ("not a ticker!", 1, 0.5, 2), ("SAP.DE", "abc", 220, 250)):
            with self.assertRaises(j.JournalError):
                j.add_entry(doc, args[0], args[1], args[2], args[3], D(2026, 12, 10))
        self.assertEqual(doc["entries"], [])

    def test_find_open(self):
        doc = {"entries": []}
        sap(doc)
        sap(doc)
        with self.assertRaises(j.JournalError) as cm:
            j.find_open(doc, "SAP.DE")
        self.assertIn("--id", str(cm.exception))
        self.assertEqual(j.find_open(doc, eid=2)["id"], 2)
        with self.assertRaises(j.JournalError):
            j.find_open(doc, "AAPL")

    def test_close(self):
        e = sap()
        j.close_entry(e, "245", D(2026, 12, 15))
        self.assertEqual((e["close_price"], e["how"]), (245.0, "manual"))
        with self.assertRaises(j.JournalError):
            j.close_entry(e, 246, D(2026, 12, 16))
        with self.assertRaises(j.JournalError):
            j.close_entry(sap(), 240, D(2026, 12, 9))


class Evaluate(unittest.TestCase):
    def test_target_hit(self):
        st = j.evaluate(sap(), chart([bar("2026-12-10", 229, 231, 228, 230), bar("2026-12-11", 231, 240, 230, 238),
                                      bar("2026-12-14", 238, 251, 237, 249)]), AFTER)
        self.assertEqual((st["status"], st["how"], st["exit_date"], st["exit_price"]),
                         ("closed", "target", "2026-12-14", 250))
        self.assertEqual(st["R"], 2.0)

    def test_entry_day_does_not_count(self):
        st = j.evaluate(sap(), chart([bar("2026-12-10", 229, 260, 210, 230)], price=232), AFTER)
        self.assertEqual(st["status"], "open")
        self.assertEqual(st["exit_price"], 232)

    def test_stop_before_target_on_the_same_day(self):
        st = j.evaluate(sap(), chart([bar("2026-12-11", 230, 251, 219, 240)]), AFTER)
        self.assertEqual((st["how"], st["exit_price"], st["R"]), ("stop", 220, -1.0))

    def test_gap_fills_at_the_open(self):
        st = j.evaluate(sap(), chart([bar("2026-12-11", 215, 218, 212, 216)]), AFTER)
        self.assertEqual((st["how"], st["exit_price"]), ("stop", 215))
        self.assertEqual(st["R"], -1.5)
        self.assertIn("gap", st["notes"][0])
        st = j.evaluate(sap(), chart([bar("2026-12-11", 255, 258, 252, 256)]), AFTER)
        self.assertEqual((st["how"], st["exit_price"]), ("target", 255))

    def test_time_exit(self):
        bars = [bar("2026-12-%02d" % d, 231, 233, 229, 232) for d in (11, 14, 15, 16, 17, 18, 21, 22, 23, 28, 29)]
        st = j.evaluate(sap(hold=10), chart(bars), AFTER)
        self.assertEqual((st["how"], st["exit_date"], st["exit_price"]), ("time", "2026-12-28", 232))

    def test_manual_close_stands(self):
        e = sap(qty=4)
        j.close_entry(e, 245, D(2026, 12, 14))
        st = j.evaluate(e, chart([bar("2026-12-11", 231, 240, 229, 238), bar("2026-12-14", 238, 252, 236, 245),
                                  bar("2026-12-15", 245, 246, 200, 205)]), AFTER)
        # the same day touched the target: your own close stands; later days do not count
        self.assertEqual((st["how"], st["exit_price"], st["pnl"]), ("manual", 245, 60.0))

    def test_earlier_hit_beats_a_late_close(self):
        e = sap()
        j.close_entry(e, 245, D(2026, 12, 15))
        st = j.evaluate(e, chart([bar("2026-12-11", 228, 229, 219, 222)]), AFTER)
        self.assertEqual(st["how"], "stop")
        self.assertIn("came after the stop", st["notes"][0])

    def test_open_entry_distances(self):
        st = j.evaluate(sap(hold=10), chart([bar("2026-12-11", 231, 236, 229, 235)], price=235), DT(2026, 12, 11, 18))
        self.assertEqual(st["status"], "open")
        self.assertEqual(st["to_target_pct"], round(100 * (250 / 235.0 - 1), 2))
        self.assertEqual(st["days_left"], 9)

    def test_balance(self):
        win = j.evaluate(sap(qty=2), chart([bar("2026-12-11", 231, 251, 230, 249)]), AFTER)
        loss = j.evaluate(sap(qty=2), chart([bar("2026-12-11", 229, 231, 219, 221)]), AFTER)
        op = j.evaluate(sap(), chart([], price=240), AFTER)
        b = j.balance([win, loss, op])
        self.assertEqual((b["closed"], b["open"], b["wins"], b["losses"], b["hit_rate"]), (2, 1, 1, 1, 0.5))
        self.assertEqual(b["closed_R"], 1.0)
        self.assertEqual(b["open_R"], 1.0)
        self.assertEqual(b["money"], [{"currency": "EUR", "status": "closed", "pnl": 20.0}])


class Chart(unittest.TestCase):
    def test_parse_chart_uses_exchange_dates(self):
        # 2026-12-10 08:00 UTC = 17:00 Tokyo; a null row is skipped
        text = json.dumps({"chart": {"result": [{"meta": {"regularMarketPrice": 3373, "regularMarketTime": 1796889600,
                                                          "currency": "JPY"},
                                                 "timestamp": [1796889600 - 86400, 1796889600],
                                                 "indicators": {"quote": [{"open": [3300, None], "high": [3350, 3400],
                                                                           "low": [3290, 3330], "close": [3340, 3373]}]}}]}})
        c = j.parse_chart(text, "7203.T", "TSE")
        self.assertEqual([b["date"] for b in c["bars"]], ["2026-12-09"])
        self.assertEqual(c["price"], 3373)
        self.assertEqual(c["price_time"], "2026-12-10 17:00")
        with self.assertRaises(j.JournalError):
            j.parse_chart("{}", "7203.T", "TSE")

    def test_range_for(self):
        self.assertEqual(j.range_for(D(2026, 12, 1), D(2026, 12, 10)), "1mo")
        self.assertEqual(j.range_for(D(2026, 1, 1), D(2026, 12, 10)), "1y")


class Commands(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "trader", "journal.json")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def doc(self):
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = j.main(["--journal", self.path] + list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_add_close_status(self):
        code, out, _ = self.run_main("add", "--symbol", "SAP.DE", "--entry", "230", "--target", "250", "--stop", "220",
                                     "--now", "2026-12-10 10:00")
        self.assertEqual(code, 0)
        self.assertIn("Added #1: SAP.DE bought EUR 230.00 on 2026-12-10", out)
        self.assertIn("Nothing was placed", out)
        code, out, _ = self.run_main("close", "--symbol", "SAP.DE", "--price", "245", "--date", "2026-12-15")
        self.assertEqual(code, 0)
        self.assertIn("+6.52 %", out)
        doc = self.doc()
        self.assertEqual(doc["entries"][0]["close_price"], 245.0)
        # status against a saved chart, no network
        ts = [int((DT(2026, 12, d, 16, 30) - DT(1970, 1, 1)).total_seconds()) for d in (10, 11, 14, 15)]
        text = json.dumps({"chart": {"result": [{"meta": {"currency": "EUR"}, "timestamp": ts,
                                                 "indicators": {"quote": [{"open": [229, 231, 238, 241],
                                                                           "high": [231, 240, 244, 246],
                                                                           "low": [228, 230, 236, 240],
                                                                           "close": [230, 238, 241, 245]}]}}]}})
        with open(os.path.join(self.dir, "SAP.DE-1d.json"), "w") as fh:
            fh.write(text)
        code, out, _ = self.run_main("status", "--offline", self.dir, "--now", "2026-12-15 12:00", "--json")
        self.assertEqual(code, 0)
        got = json.loads(out)
        self.assertEqual(got["entries"][0]["how"], "manual")
        self.assertEqual(got["balance"]["wins"], 1)
        code, out, _ = self.run_main("status", "--offline", self.dir, "--now", "2026-12-15 12:00")
        self.assertIn("SAP.DE", out)

    def test_errors_go_to_stderr(self):
        code, _, err = self.run_main("close", "--symbol", "SAP.DE", "--price", "245")
        self.assertEqual(code, 1)
        self.assertIn("no open entry", err)
        code, _, err = self.run_main("close", "--price", "245")
        self.assertEqual(code, 1)

    def test_remove(self):
        self.run_main("add", "--symbol", "AAPL", "--entry", "200", "--target", "220", "--stop", "190",
                      "--date", "2026-12-10")
        code, out, _ = self.run_main("remove", "--id", "1")
        self.assertEqual(code, 0)
        self.assertEqual(self.doc()["entries"], [])

    def test_empty_status(self):
        code, out, _ = self.run_main("status", "--now", "2026-12-10 10:00")
        self.assertEqual(code, 0)
        self.assertIn("No entries yet", out)


if __name__ == "__main__":
    unittest.main()
