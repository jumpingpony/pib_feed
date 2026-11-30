#!/usr/bin/env python3
"""PRS Legislative Research: row parsing, year ordering, and backfill iteration."""
import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import prsindia

IST = prsindia.IST
NOW = dt.datetime(2026, 11, 30, 12, tzinfo=IST)


def prs_page(*rows: tuple[str, str, str]) -> str:
    # Chrome anchor outside views-row must be ignored cleanly.
    chrome = '<div class="nav"><a href="/billtrack/chrome-ignored">Chrome Link</a></div>'
    chunks = []
    for href, title, badge in rows:
        status = f'<span class="status-passed">{badge}</span>' if badge else ""
        chunks.append(f'<div class="views-row"><a href="{href}">{title}</a>{status}</div>')
    return chrome + "".join(chunks)


class TestCollectAndDates(unittest.TestCase):
    def test_collect_parses_views_rows_excludes_section_root_and_extracts_status(self):
        bills_feed = prsindia.FEEDS[0]
        page = prs_page(
            ("/billtrack", "Bills Home", ""),
            ("/billtrack/category/finance", "Finance Cat", ""),
            ("/billtrack/the-finance-bill-2026", "The Finance Bill, 2026", "Passed"),
            ("/billtrack/the-finance-bill-2026", "Duplicate Title", "Pending"),
        )
        items = prsindia.collect(bills_feed, page)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "The Finance Bill, 2026")
        self.assertEqual(items[0]["status"], "Passed")
        self.assertEqual(items[0]["year"], 2026)

    def test_assign_dates_preserves_order_and_carries_previous_year_forward(self):
        items = [
            {"year": 2026, "title": "A"},
            {"year": None, "title": "Undated middle row"},
            {"year": 2025, "title": "C"},
        ]
        prsindia.assign_dates(items, NOW)
        self.assertGreater(items[0]["when"], items[1]["when"])
        self.assertGreater(items[1]["when"], items[2]["when"])
        self.assertEqual(items[1]["when"].year, 2026)


class TestRunFeedAndDetails(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.out, True)

    def test_acts_and_budgets_continue_past_published_row_zero(self):
        detail_html = (
            '<div class="field-name-body"><div class="field-item even">'
            "<p>Budget highlights.</p></div></div></div>"
            '<div class="field-name-field-ministry"><div class="field-item even">'
            "Finance</div></div>"
            '<a href="/files/budget/budget_parliament/2026/b.pdf">PDF</a>'
        )
        cases = {
            "prs-acts": (
                prsindia.FEEDS[1],
                prs_page(
                    ("/files/bills_acts/acts_parliament/2026/act-top.pdf", "Top Act 2026", ""),
                    ("/files/bills_acts/acts_parliament/2026/act-below.pdf", "New Below Act 2026", ""),
                    ("/files/bills_acts/acts_parliament/2024/act-old.pdf", "Old Act 2024", ""),
                ),
                "https://prsindia.org/files/bills_acts/acts_parliament/2026/act-top.pdf",
                "New Below Act 2026",
                [],
            ),
            "prs-budgets": (
                prsindia.FEEDS[2],
                prs_page(
                    ("/budgets/parliament/union-budget-2026-top", "Budget Top 2026", ""),
                    ("/budgets/parliament/union-budget-2026-new", "Budget Inserted Below 2026", ""),
                ),
                "https://prsindia.org/budgets/parliament/union-budget-2026-top",
                "Budget Inserted Below 2026",
                [detail_html],
            ),
        }
        for key, (feed, page, top_link, expected_title, detail_side_effect) in cases.items():
            with self.subTest(feed=key):
                pub_block = (
                    f"<item><title>Top</title><link>{top_link}</link>"
                    "<pubDate>Wed, 01 Jul 2026 00:00:00 +0530</pubDate></item>"
                )
                with patch.object(prsindia, "OUT_DIR", self.out), patch.object(
                    prsindia, "PUBLISHED_BASE_URL", "https://example.invalid"
                ), patch.object(
                    prsindia, "load_published", return_value={top_link: (NOW, pub_block)}
                ), patch.object(
                    prsindia, "fetch", side_effect=[page, *detail_side_effect]
                ):
                    kept = prsindia.run_feed(Mock(), feed, NOW)

                self.assertEqual(kept, 2)
                with open(os.path.join(self.out, key, "feed.xml"), encoding="utf-8") as f:
                    xml = f.read()
                self.assertIn(expected_title, xml)
                self.assertNotIn("Old Act 2024", xml)
                if key == "prs-budgets":
                    self.assertIn("Budget highlights.", xml)
                    self.assertIn("application/pdf", xml)

    def test_fetch_failure_retains_published_history(self):
        bill_link = "https://prsindia.org/billtrack/kept-bill-2026"
        pub_block = f"<item><title>Kept</title><link>{bill_link}</link><pubDate>Wed, 01 Jul 2026 00:00:00 +0530</pubDate></item>"
        with patch.object(prsindia, "OUT_DIR", self.out), patch.object(
            prsindia, "load_published", return_value={bill_link: (NOW, pub_block)}
        ), patch.object(prsindia, "fetch", return_value=None):
            kept = prsindia.run_feed(Mock(), prsindia.FEEDS[0], NOW)

        self.assertEqual(kept, 1)
        with open(os.path.join(self.out, "prs-bills", "feed.xml"), encoding="utf-8") as f:
            self.assertIn(bill_link, f.read())


if __name__ == "__main__":
    unittest.main()
