#!/usr/bin/env python3
"""Made Easy and NextIAS: edition ids, crux detection, release links."""
import datetime as dt
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import meca

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
BASE = "https://github.com/jumpingpony/pib_feed/releases/download/{feed}-{year}"

STANDARD = {
    "id": 2024110,
    "title": "Monthly Current Affairs — November 2024",
    "date": dt.datetime(2024, 11, 1, tzinfo=IST),
    "link": "https://example.com/nov-2024.pdf",
    "pdf": "https://example.com/nov-2024.pdf",
    "archival_name": "nextias_monthly-current-affairs_2024-11.pdf",
}
CRUX = {
    "id": 2024111,
    "title": "Monthly Current Affairs — November 2024 (The Crux)",
    "date": dt.datetime(2024, 11, 15, tzinfo=IST),
    "link": "https://example.com/nov-2024-crux.pdf",
    "pdf": "https://example.com/nov-2024-crux.pdf",
    "archival_name": "nextias_monthly-current-affairs_2024-11_crux.pdf",
}


def nextias_feed() -> dict:
    return next(feed for feed in meca.FEEDS if feed["key"] == "nextias-magazine")


class TestArchiveUrls(unittest.TestCase):
    def test_release_link_follows_edition_year(self):
        with patch.object(meca, "ARCHIVE_MODE", "archive"), patch.object(
            meca, "ARCHIVE_BASE_URL", BASE
        ):
            self.assertEqual(meca.archive_tag_for("madeeasy-weekly", STANDARD), "madeeasy-weekly-2024")
            self.assertEqual(
                meca.item_pdf_url("madeeasy-weekly", STANDARD),
                "https://github.com/jumpingpony/pib_feed/releases/download/madeeasy-weekly-2024/"
                + STANDARD["archival_name"],
            )


class TestEditionIds(unittest.TestCase):
    def test_standard_and_crux_editions_do_not_collide(self):
        feed = nextias_feed()
        items = {
            STANDARD["id"]: meca.render_item(feed["key"], STANDARD).strip(),
            CRUX["id"]: meca.render_item(feed["key"], CRUX).strip(),
        }

        self.assertEqual(len(items), 2, "items must not overwrite each other")
        xml = meca.build_feed(feed, items)
        self.assertIn("Monthly Current Affairs — November 2024</title>", xml)
        self.assertIn("Monthly Current Affairs — November 2024 (The Crux)</title>", xml)

    def test_six_digit_guids_normalize_to_distinct_ids(self):
        standard_xml = """<item>
          <title>Monthly Current Affairs — November 2024</title>
          <guid isPermaLink="false">urn:meca:nextias-magazine:202411</guid>
        </item>"""
        crux_xml = """<item>
          <title>Monthly Current Affairs — December 2024 (The Crux)</title>
          <guid isPermaLink="false">urn:meca:nextias-magazine:202412</guid>
        </item>"""

        self.assertEqual(meca._guid_id(standard_xml), 2024110)
        self.assertEqual(meca._guid_id(crux_xml), 2024121)

    def test_untitled_august_issue_is_detected_as_crux(self):
        # The August 2026 edition ships without "(THE CRUX)" in the listing
        # title; the month itself marks it.
        records = [
            {
                "name": "August, 2026",
                "type": "pdf",
                "url": "https://www.nextias.com/magazines/monthly-current-affairs-august-2026.pdf",
            },
            {
                "name": "December, 2023",
                "type": "pdf",
                "url": "https://www.nextias.com/magazines/monthly-current-affairs-december-2023.pdf",
            },
            {
                "name": "November, 2026",
                "type": "video",
                "url": "https://cdn.example/ignored.mp4",
            },
        ]
        with patch.object(meca, "_nx_items", return_value=records):
            articles = meca.collect_nextias(None, newest_id=0)

        self.assertEqual(len(articles), 1)
        article = articles[0]
        self.assertEqual(article["id"], 2026081)
        self.assertEqual(article["title"], "Monthly Current Affairs — August 2026 (The Crux)")
        self.assertEqual(article["archival_name"], "nextias_monthly-current-affairs_2026-08_crux.pdf")
        self.assertEqual(article["date"].day, 15)

    def test_incremental_issue_uses_discovery_date_newest_first(self):
        # NextIAS uploads monthly issues weeks into the following month and
        # GraphQL returns listContent unsorted; on incremental runs, stamp
        # newer issues with later discovery times so readers order them right.
        records = [
            {
                "name": "October, 2026",
                "type": "pdf",
                "url": "https://www.nextias.com/magazines/monthly-current-affairs-october-2026.pdf",
            },
            {
                "name": "December, 2026",
                "type": "pdf",
                "url": "https://www.nextias.com/magazines/monthly-current-affairs-december-2026.pdf",
            },
            {
                "name": "November, 2026",
                "type": "pdf",
                "url": "https://www.nextias.com/magazines/monthly-current-affairs-november-2026.pdf",
            },
        ]
        discovered_at = dt.datetime(2026, 12, 31, 9, 0, tzinfo=IST)
        with patch.object(meca, "_nx_items", return_value=records), patch.object(
            meca, "_now_ist", return_value=discovered_at
        ):
            articles = meca.collect_nextias(None, newest_id=2026101)

        self.assertEqual([a["id"] for a in articles], [2026121, 2026111])
        self.assertEqual(articles[0]["date"], discovered_at)
        self.assertEqual(articles[1]["date"], discovered_at - dt.timedelta(seconds=1))


class TestMadeEasyGraphQL(unittest.TestCase):
    def test_collect_parses_dashes_and_cross_year_weeks(self):
        tree = {
            meca.ME_ROOT_LIST_ID: [
                {"id": "y26", "name": "2026", "status": 1},
                {"id": "y25", "name": "2025", "status": 0},
            ],
            "y26": [
                {
                    "id": "m12",
                    "name": "December",
                    "status": 1,
                    "listContent": [
                        {
                            "name": "27 Dec \u2013 02 Jan",
                            "type": "pdf",
                            "url": "https://cdn.example/cross.pdf",
                        },
                        {
                            "name": "18 Dec - 24 Dec",
                            "type": "pdf",
                            "url": "https://cdn.example/dec24.pdf",
                        },
                        {
                            "name": "27 Nov \u2013 03 Dec",
                            "type": "pdf",
                            "url": "https://cdn.example/dec03.pdf",
                        },
                        {
                            "name": "Ignored video",
                            "type": "video",
                            "url": "https://cdn.example/v.mp4",
                        },
                    ],
                }
            ],
        }
        with patch.object(meca, "_me_lists", side_effect=lambda session, list_id: tree.get(list_id, [])):
            items = meca.collect_made_easy(None, newest_id=2277)

        self.assertEqual([it["id"] for it in items], [20270102, 20261224, 20261203])
        self.assertEqual(items[0]["title"], "Weekly Current Affairs (27 Dec - 02 Jan, 2027)")
        self.assertEqual(items[0]["archival_name"], "madeeasy_weekly_2027-01-02.pdf")
        self.assertEqual(items[1]["title"], "Weekly Current Affairs (18 Dec - 24 Dec, 2026)")
        self.assertEqual(items[1]["link"], meca.ME_WEEKLY)
        self.assertEqual(items[1]["pdf"], "https://cdn.example/dec24.pdf")

    def test_run_feed_skips_legacy_items_with_matching_archival_name(self):
        legacy_xml = """<item>
          <title>Weekly Current Affairs (04 Dec - 10 Dec, 2026)</title>
          <guid isPermaLink="false">urn:meca:madeeasy-weekly:2277</guid>
          <pubDate>Thu, 10 Dec 2026 00:00:00 +0530</pubDate>
          <enclosure url="https://github.com/jumpingpony/pib_feed/releases/download/madeeasy-weekly-2026/madeeasy_weekly_2026-12-10.pdf" type="application/pdf" />
        </item>"""
        candidates = [
            {
                "id": 20261217,
                "link": meca.ME_WEEKLY,
                "title": "Weekly Current Affairs (11 Dec - 17 Dec, 2026)",
                "date": dt.datetime(2026, 12, 17, tzinfo=IST),
                "pdf": "https://cdn.example/dec17.pdf",
                "archival_name": "madeeasy_weekly_2026-12-17.pdf",
            },
            {
                "id": 20261210,
                "link": meca.ME_WEEKLY,
                "title": "Weekly Current Affairs (04 Dec - 10 Dec, 2026)",
                "date": dt.datetime(2026, 12, 10, tzinfo=IST),
                "pdf": "https://cdn.example/dec10.pdf",
                "archival_name": "madeeasy_weekly_2026-12-10.pdf",
            },
        ]
        feed = {
            "key": "madeeasy-weekly",
            "title": "Weekly Current Affairs - Made Easy",
            "desc": "desc",
            "link": meca.ME_WEEKLY,
            "collect": lambda session, newest_id: candidates,
            "max_items": 200,
        }
        written = {}
        with patch.object(meca, "load_published", return_value={2277: legacy_xml}), \
             patch.object(meca, "write_feed", side_effect=lambda f, xml, count: written.update(xml=xml, count=count)), \
             patch.object(meca, "ARCHIVE_MODE", "link"):
            count = meca.run_feed(None, feed)

        self.assertEqual(count, 2)
        self.assertNotIn("urn:meca:madeeasy-weekly:20261210", written["xml"])
        self.assertIn("urn:meca:madeeasy-weekly:20261217", written["xml"])
        self.assertIn("urn:meca:madeeasy-weekly:2277", written["xml"])


if __name__ == "__main__":
    unittest.main()
