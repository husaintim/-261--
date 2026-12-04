from datetime import date
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock
import requests
from prime.hw4 import (
    variant_info,
    days,
    boundaries,
    complete_rows,
    compare_rows,
    parse_rate,
    fetch_xml,
    build_report,
    load_rate,
    get_cached,
)


def xml(d, value="80,00", currency="USD", nominal="1", unit=None, effective=None):
    return (
        f'<?xml version="1.0" encoding="windows-1251"?><ValCurs Date="{(effective or d):%d.%m.%Y}">'
        f"<Valute><CharCode>{currency}</CharCode><Nominal>{nominal}</Nominal><Value>{value}</Value>"
        + (f"<VunitRate>{unit}</VunitRate>" if unit is not None else "")
        + "</Valute></ValCurs>"
    ).encode("cp1251")


class API:
    def __init__(self, fail_day=None, status=200):
        self.fail_day = fail_day
        self.status = status
        self.calls = []

    def __call__(self, url, params, timeout, headers):
        self.assert_timeout = timeout
        d = date.fromisoformat("-".join(reversed(params["date_req"].split("/"))))
        self.calls.append(d)
        response = Mock()
        response.status_code = self.status if d == self.fail_day else 200
        response.headers = {}
        response.content = xml(d)
        return response

    def fetch(self, d):
        return fetch_xml(d, get=self, sleep=lambda _: None)


class HomeworkTests(unittest.TestCase):
    def setUp(self):
        self.start, self.end, self.currency = variant_info(52)
        self.rows = [
            (d.isoformat(), 11, 10, 800000) for d in days(self.start, self.end)
        ]
        self.problem = date(2025, 5, 30)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def count(self):
        return self.db.execute("SELECT count(*) FROM fx_rates_hw4").fetchone()[0]

    def test_variant_and_fill(self):
        self.assertEqual(
            (self.start.isoformat(), self.end.isoformat(), self.currency),
            ("2025-05-28", "2025-06-03", "USD"),
        )
        self.assertEqual(variant_info(3)[2], "JPY")
        lo, hi = boundaries(self.start, self.end)
        self.assertEqual(hi.date(), date(2025, 6, 4))
        self.assertEqual(str(lo.tzinfo), "UTC")
        rows = complete_rows([(self.start, 11, 10, 800000)], self.start, self.end)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[1][1:], (0, 0, 0))
        with self.assertRaisesRegex(ValueError, "2025-05-29"):
            compare_rows(
                rows,
                [(d, a + int(i == 1), s, k) for i, (d, a, s, k) in enumerate(rows)],
            )

    def test_four_required_scenarios(self):
        # Входные платежи и ответы API тестовые, не учебные замеры.
        first = API(self.problem, 503)
        report1 = build_report(self.rows, self.currency, self.db, first.fetch)
        self.assertEqual(first.calls.count(self.problem), 3)
        self.assertEqual(len(first.calls), 9)
        self.assertEqual(self.count(), 6)
        self.assertEqual(len(report1), 7)
        missing = [r for r in report1 if not r["rate"]]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["note"], "HTTP 503")
        self.assertTrue(all(r["revenue_kopecks"] == 800000 for r in report1))
        second = API()
        report2 = build_report(self.rows, self.currency, self.db, second.fetch)
        self.assertEqual(second.calls, [self.problem])
        self.assertEqual(self.count(), 7)
        self.assertTrue(all(r["revenue_currency"] == "100.00" for r in report2))
        third = API()
        report3 = build_report(self.rows, self.currency, self.db, third.fetch)
        self.assertEqual(third.calls, [])
        self.assertEqual(report2, report3)
        self.assertEqual(self.count(), 7)
        with sqlite3.connect(":memory:") as other:
            fourth = API(self.problem, 403)
            report4 = build_report(self.rows, self.currency, other, fourth.fetch)
            self.assertEqual(fourth.calls.count(self.problem), 1)
            self.assertEqual(len(fourth.calls), 7)
            self.assertEqual(len(report4), 7)
            self.assertEqual(report4[2]["note"], "HTTP 403")
            self.assertTrue(all(r["revenue_kopecks"] == 800000 for r in report4))

    def test_corrected_rate(self):
        before = build_report(self.rows, self.currency, self.db, API().fetch)
        load_rate(
            self.db,
            self.problem,
            "USD",
            lambda d: xml(d, "100,00", unit="100,00"),
            refresh=True,
        )
        api = API()
        after = build_report(self.rows, self.currency, self.db, api.fetch)
        self.assertEqual(self.count(), 7)
        self.assertEqual(api.calls, [])
        self.assertEqual(before[2]["revenue_currency"], "100.00")
        self.assertEqual(after[2]["revenue_currency"], "80.00")
        self.assertEqual(before[:2] + before[3:], after[:2] + after[3:])
        self.assertEqual(
            [x["revenue_kopecks"] for x in before],
            [x["revenue_kopecks"] for x in after],
        )

    def test_nominal_and_effective_date(self):
        day = date(2025, 6, 1)
        effective = date(2025, 5, 31)
        rate = parse_rate(
            xml(day, "55,00", "JPY", "100", effective=effective), day, "JPY"
        )
        self.assertEqual(rate.rate, Decimal("0.55"))
        self.assertEqual(rate.cbr_date, effective)

    def test_retry_timeout_and_429(self):
        ok = Mock(status_code=200, content=b"ok", headers={})
        busy = Mock(status_code=429, headers={"Retry-After": "2"})
        get = Mock(side_effect=[requests.Timeout(), busy, ok])
        sleep = Mock()
        self.assertEqual(fetch_xml(self.problem, get, sleep), b"ok")
        self.assertEqual(get.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])


if __name__ == "__main__":
    unittest.main()
