#!/usr/bin/env python3
"""MP-IDSA publications and consolidated news-digest feed tests."""
import datetime as dt
import os
import sys
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import idsa

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
NOW = dt.datetime(2026, 12, 3, 22, 0, tzinfo=IST)


def digest_feed() -> dict:
    return next(f for f in idsa.FEEDS if f["key"] == "idsa-news-digests")


class TestDigestDateParsing(unittest.TestCase):
    def test_parses_observed_idsa_formats_and_clamps_future(self):
        cases = [
            ("December 2026", "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_December_2026.pdf", 2026, (2026, 12, 3)),
            ("November 2026", "https://idsa.in/wp-content/uploads/2024/01/West-Asia-Digest-November-2026.pdf", 2026, (2026, 11, 15)),
            ("Volume 9 Issue 4 April 2026", "https://idsa.in/wp-content/uploads/2024/05/eamm-9-4-26.pdf", 2026, (2026, 4, 15)),
            ("Vol 6, No. 07, 16-22 February 2026", "https://idsa.in/wp-content/uploads/2024/01/POKNewsDigest_6_07.pdf", 2026, (2026, 2, 22)),
            ("Vol. 8 | No. 04 | 16 February 2026", "https://idsa.in/wp-content/uploads/2024/01/Strategic-Digest-8-04-160226.pdf", 2026, (2026, 2, 16)),
            ("Volume 5, Issue 3, July-September 2026", "https://idsa.in/wp-content/uploads/2024/01/nts-digest-jul-sep-2026.pdf", 2026, (2026, 9, 28)),
            ("Volume 8, Issue 11, Noveber 2025", "https://idsa.in/wp-content/uploads/2024/05/eamm-8-11-25.pdf", 2025, (2025, 11, 15)),
            ("Eurasia Digest: Vol. 5 | No. 12 | Deceember 2025", "https://idsa.in/wp-content/uploads/2024/05/ED-05-12-2025.pdf", 2025, (2025, 12, 15)),
        ]
        for label, url, year_hint, expected in cases:
            with self.subTest(label=label):
                parsed = idsa._parse_digest_date(label, url, year_hint, NOW)
                self.assertEqual((parsed.year, parsed.month, parsed.day), expected)
                self.assertLessEqual(parsed, NOW)


class TestDigestPageParsing(unittest.TestCase):
    def test_parses_current_issue_download_and_accordion_links(self):
        html_doc = """
        <div class="inner-content-area">
          <div class="aboutdigest"><div class="aboutdigest-content"></div></div>
          <h3>Volume 9 | Issue 10 | October 2026 [<a href="https://www.idsa.in/wp-content/uploads/2024/05/eamm-9-10-26.pdf">DOWNLOAD</a>]</h3>
          <h2 class="heading-bar">Issues</h2>
          <div class="ea-card"><h3 class="ea-header"><a href="#">2026</a></h3>
            <div class="ea-body"><ul>
              <li><a href="../wp-content/uploads/2024/05/eamm-9-9-26.pdf">Volume 9 Issue 9 September 2026</a></li>
            </ul></div>
          </div>
          <div class="ea-card"><h3 class="ea-header"><a href="#">2024</a></h3>
            <div class="ea-body"><ul>
              <li><a href="/wp-content/uploads/2024/05/eamm-old.pdf">January 2024</a></li>
            </ul></div>
          </div>
        </div><footer></footer>
        """
        items = idsa.parse_digest_page(
            "east-asia-military-monitor",
            "East Asia Military Monitor",
            html_doc,
            {"2026", "2025"},
            NOW,
        )
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "East Asia Military Monitor — Volume 9 | Issue 10 | October 2026")
        self.assertEqual(items[0]["link"], "https://idsa.in/wp-content/uploads/2024/05/eamm-9-10-26.pdf")
        self.assertEqual(items[1]["link"], "https://idsa.in/wp-content/uploads/2024/05/eamm-9-9-26.pdf")

    def test_filters_cross_pasted_eaem_links_from_daily_media_updates(self):
        html_doc = """
        <div class="inner-content-area">
          <div class="aboutdigest"><div class="aboutdigest-content"></div></div>
          <h3>CURRENT ISSUE | <a href="https://idsa.in/wp-content/uploads/2026/11/Daily-Media-Updates-Nov-2026.pdf">November 2026</a></h3>
          <h2 class="heading-bar">Issues</h2>
          <div class="ea-card"><h3 class="ea-header"><a href="#">2026</a></h3>
            <div class="ea-body"><ul>
              <li><a href="https://idsa.in/wp-content/uploads/2026/10/eaem-oct-2026.pdf">East Asia Economic Monitor: October 2026</a></li>
            </ul></div>
          </div>
        </div><footer></footer>
        """
        items = idsa.parse_digest_page(
            "daily-media-updates",
            "Daily Media Updates",
            html_doc,
            {"2026", "2025"},
            NOW,
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["title"], "Daily Media Updates — November 2026")


class TestDigestFeedBuild(unittest.TestCase):
    def test_incremental_run_stamps_new_items_at_discovery_time_and_caps_100(self):
        feed = {**digest_feed(), "max_items": 2}
        published_block = (
            "<item><title>Cyber Digest — November 2026</title>"
            "<link>https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_November_2026.pdf</link>"
            "<guid isPermaLink=\"true\">https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_November_2026.pdf</guid>"
            "<pubDate>Sun, 29 Nov 2026 12:00:00 +0530</pubDate>"
            "<description>Old</description>"
            "<content:encoded><![CDATA[<p>Old</p>]]></content:encoded></item>"
        )
        candidates = [
            {
                "link": "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_December_2026.pdf",
                "pdf": "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_December_2026.pdf",
                "source_url": "https://idsa.in/news-digest/cyber-digest",
                "series": "Cyber Digest",
                "issue_label": "December 2026",
                "title": "Cyber Digest — December 2026",
                "cover_date": NOW,
            },
            {
                "link": "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_November_2026.pdf",
                "pdf": "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_November_2026.pdf",
                "source_url": "https://idsa.in/news-digest/cyber-digest",
                "series": "Cyber Digest",
                "issue_label": "November 2026",
                "title": "Cyber Digest — November 2026",
                "cover_date": dt.datetime(2026, 11, 15, 12, tzinfo=IST),
            },
            {
                "link": "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_October_2026.pdf",
                "pdf": "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_October_2026.pdf",
                "source_url": "https://idsa.in/news-digest/cyber-digest",
                "series": "Cyber Digest",
                "issue_label": "October 2026",
                "title": "Cyber Digest — October 2026",
                "cover_date": dt.datetime(2026, 10, 15, 12, tzinfo=IST),
            },
        ]
        written = {}
        with patch.object(
            idsa,
            "load_published",
            return_value={
                "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_November_2026.pdf": (
                    dt.datetime(2026, 11, 29, 12, tzinfo=IST),
                    published_block,
                )
            },
        ), patch.object(idsa, "collect_digests", return_value=candidates), patch.object(
            idsa, "write_feed", side_effect=lambda f, xml, cnt: written.update({"xml": xml, "cnt": cnt})
        ):
            kept = idsa.run_digest_feed(None, feed, NOW)

        self.assertEqual(kept, 2)
        root = ET.fromstring(written["xml"])
        items = root.findall("./channel/item")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].findtext("title"), "Cyber Digest — December 2026")
        self.assertIn("03 Dec 2026 22:00:00 +0530", items[0].findtext("pubDate"))
        self.assertEqual(items[1].findtext("title"), "Cyber Digest — November 2026")
        self.assertEqual(
            items[0].find("enclosure").attrib["url"],
            "https://idsa.in/wp-content/uploads/2023/06/Cyber_Digest_December_2026.pdf",
        )


if __name__ == "__main__":
    unittest.main()
