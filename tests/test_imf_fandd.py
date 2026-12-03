#!/usr/bin/env python3
"""Unit tests for the IMF Finance & Development RSS builder (network-mocked)."""
import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import imf_fandd

CONTENT_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"

CROSSREF_PAYLOAD = {
    "message": {
        "items": [
            {
                "DOI": "10.5089/9798229037389.022",
                "volume": "0063",
                "issue": "004",
                "published-print": {"date-parts": [[2026, 12]]},
                "created": {"date-time": "2026-11-30T22:05:06Z"},
                "title": ["Finance &amp; Development, December 2026: Central Banking"],
                "subtitle": ["Fighting inflation in an age of high debt"],
                "abstract": (
                    "<jats:p>Inflation is up and public debt is high.<br />"
                    "Central banks face intersecting pressures.</jats:p>"
                ),
                "resource": {
                    "primary": {
                        "URL": "https://elibrary.imf.org/view/journals/022/0063/004/022.0063.issue-004-en.xml?cid=573218-com-dsp-crossref"
                    }
                },
            },
            {
                "DOI": "10.5089/9798229034852.022",
                "volume": "63",
                "issue": "1",
                "published-print": {"date-parts": [[2026, 3]]},
                "created": {"date-time": "2026-03-02T22:20:08Z"},
                "title": ["Finance &amp; Development, March 2026"],
                "subtitle": ["The Debt Reckoning"],
                "abstract": "<jats:p>Finance &amp; Development, March 2026</jats:p>",
                "resource": {
                    "primary": {
                        "URL": "https://elibrary.imf.org/view/journals/022/0063/001/022.0063.issue-001-en.xml?cid=573166"
                    }
                },
            },
            {
                "DOI": "10.5089/9798400260179.022",
                "volume": "0060",
                "issue": "004",
                "published-print": {"date-parts": [[2023, 11]]},
                "created": {"date-time": "2023-11-01T10:00:00Z"},
                "title": ["Finance &amp; Development, December 2023"],
                "subtitle": ["Artificial Intelligence"],
                "abstract": "<jats:p>AI and economics.</jats:p>",
                "resource": {
                    "primary": {
                        "URL": "https://elibrary.imf.org/view/journals/022/0060/004/022.0060.issue-004-en.xml"
                    }
                },
            },
        ]
    }
}

SITEMAP_INDEX_XML = """<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://www.elibrary.imf.org/sitemap/IMFSG/2026/12/ISSUE-1.xml</loc></sitemap>
  <sitemap><loc>https://www.elibrary.imf.org/sitemap/IMFSG/2026/12/ARTICLE-1.xml</loc></sitemap>
  <sitemap><loc>https://www.elibrary.imf.org/sitemap/IMFSG/2026/03/ISSUE-1.xml</loc></sitemap>
  <sitemap><loc>https://www.elibrary.imf.org/sitemap/IMFSG/2026/03/ARTICLE-1.xml</loc></sitemap>
</sitemapindex>
"""

DEC_ISSUE_XML = """<urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sm:url><sm:loc>https://www.elibrary.imf.org/view/journals/022/0063/004/022.0063.issue-004-en.xml</sm:loc></sm:url>
  <sm:url><sm:loc>https://www.elibrary.imf.org/view/journals/022/0063/004/022.0063.issue-004-en.pdf</sm:loc></sm:url>
</urlset>"""

MAR_ARTICLE_XML = """<urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:ifp="http://www.ifactory.com/press">
  <sm:url><sm:loc>https://www.elibrary.imf.org/view/journals/022/0063/001/article-A003-en.xml</sm:loc><ifp:title>Feature: Second Article</ifp:title></sm:url>
  <sm:url><sm:loc>https://www.elibrary.imf.org/view/journals/022/0063/001/article-A003-en.pdf</sm:loc><ifp:title>Feature: Second Article</ifp:title></sm:url>
  <sm:url><sm:loc>https://www.elibrary.imf.org/view/journals/022/0063/001/article-A001-en.xml</sm:loc><ifp:title>Editor&#8217;s Letter: Testing Debt Limits</ifp:title></sm:url>
  <sm:url><sm:loc>https://www.elibrary.imf.org/view/journals/022/0063/001/article-A001-en.pdf</sm:loc><ifp:title>Editor&#8217;s Letter: Testing Debt Limits</ifp:title></sm:url>
</urlset>"""


def fake_resp(status: int, *, json_data=None, text: str = ""):
    r = MagicMock()
    r.status_code = status
    r.text = text
    if json_data is not None:
        r.json.return_value = json_data
    return r


class TestCrossrefParsing(unittest.TestCase):
    def test_parses_issues_filters_year_and_normalizes_urls(self):
        issues = imf_fandd.parse_crossref_items(CROSSREF_PAYLOAD, min_year=2024)
        self.assertEqual(len(issues), 2)

        dec, mar = issues
        self.assertEqual(
            dec["title"],
            "Finance & Development, December 2026: Central Banking — Fighting inflation in an age of high debt",
        )
        self.assertEqual(
            dec["guid"],
            "https://www.elibrary.imf.org/view/journals/022/0063/004/022.0063.issue-004-en.xml",
        )
        self.assertEqual(
            dec["pdf"],
            "https://www.elibrary.imf.org/view/journals/022/0063/004/022.0063.issue-004-en.pdf",
        )
        self.assertEqual(len(dec["paragraphs"]), 2)
        self.assertEqual(dec["date"], dt.datetime(2026, 11, 30, 22, 5, 6, tzinfo=dt.timezone.utc))

        self.assertEqual(mar["title"], "Finance & Development, March 2026: The Debt Reckoning")
        self.assertEqual(mar["volume"], "0063")
        self.assertEqual(mar["issue"], "001")
        # Stub abstract repeating the issue title is omitted.
        self.assertEqual(mar["paragraphs"], [])

    def test_title_deduplication_and_jats_cleaning(self):
        cases = [
            ("Finance &amp; Development, June 2026", "Geoeconomics", "Finance & Development, June 2026: Geoeconomics"),
            ("Finance & Development, June 2026: Geoeconomics", "Geoeconomics", "Finance & Development, June 2026: Geoeconomics"),
            ("Finance & Development, Dec 2026: Central Banking", "High Debt", "Finance & Development, Dec 2026: Central Banking — High Debt"),
        ]
        for raw_title, sub, expected in cases:
            with self.subTest(raw_title=raw_title, sub=sub):
                self.assertEqual(imf_fandd.format_issue_title(raw_title, sub), expected)


class TestSitemapEnrichment(unittest.TestCase):
    def test_sorts_toc_articles_in_order(self):
        articles = imf_fandd.parse_article_sitemap(MAR_ARTICLE_XML, "0063", "001")
        self.assertEqual([a["code"] for a in articles], [1, 3])
        self.assertEqual(articles[0]["title"], "Editor\u2019s Letter: Testing Debt Limits")
        self.assertTrue(articles[0]["pdf"].endswith("article-A001-en.pdf"))

    def test_skips_sub_sitemaps_when_index_returns_waf_405(self):
        issues = imf_fandd.parse_crossref_items(CROSSREF_PAYLOAD, min_year=2024)
        session = MagicMock()
        session.get.return_value = fake_resp(405, text="<html>Human Verification</html>")

        imf_fandd.enrich_from_sitemaps(session, issues, {i["guid"] for i in issues})
        self.assertEqual(session.get.call_count, 1)
        self.assertEqual(issues[0]["articles"], [])


class TestRenderingAndRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))

    def test_rendered_feed_passes_structure_and_pdf_link_rules(self):
        issues = imf_fandd.parse_crossref_items(CROSSREF_PAYLOAD, min_year=2024)
        issues[1]["articles"] = imf_fandd.parse_article_sitemap(MAR_ARTICLE_XML, "0063", "001")
        items = {i["guid"]: imf_fandd.render_item(i).strip() for i in issues}
        xml = imf_fandd.build_feed(items)

        root = ET.fromstring(xml)
        channel = root.find("channel")
        rendered = channel.findall("item")
        self.assertEqual(len(rendered), 2)
        for item in rendered:
            self.assertIsNone(item.find("enclosure"))
            desc = item.findtext("description") or ""
            body = item.findtext(CONTENT_TAG) or ""
            self.assertIn("<p>", body)
            self.assertIn("issue-", body)
            self.assertIn(".pdf", body)
            self.assertNotEqual(desc.strip(), body.strip())

        self.assertIn("Table of Contents", rendered[1].findtext(CONTENT_TAG))
        self.assertIn(imf_fandd.TOC_MARKER, rendered[1].findtext(CONTENT_TAG))

    def test_merge_and_toc_self_repair_preserves_pubdate(self):
        session = MagicMock()
        cold_map = {
            imf_fandd.CROSSREF_API: fake_resp(200, json_data=CROSSREF_PAYLOAD),
            imf_fandd.SITEMAP_INDEX: fake_resp(405, text="<html>captcha</html>"),
        }
        session.get.side_effect = lambda url, **kw: cold_map[url]

        with (
            patch.object(imf_fandd, "OUT_DIR", self.tmp),
            patch.object(imf_fandd, "PUBLISHED_BASE_URL", ""),
        ):
            self.assertEqual(imf_fandd.run(session), 0)

        feed_path = os.path.join(self.tmp, "imf-fandd", "feed.xml")
        with open(feed_path, encoding="utf-8") as handle:
            published_xml = handle.read()
        # Stamp a distinct existing pubDate on the newest item to verify preservation on repair.
        custom_pub = "Tue, 01 Dec 2026 09:00:00 +0000"
        published_xml = published_xml.replace(
            "Mon, 30 Nov 2026 22:05:06 +0000", custom_pub, 1
        )

        dec_art_xml = """<urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:ifp="http://www.ifactory.com/press">
          <sm:url><sm:loc>https://www.elibrary.imf.org/view/journals/022/0063/004/article-A001-en.xml</sm:loc><ifp:title>Editor's Letter: Central Banking</ifp:title></sm:url>
        </urlset>"""
        warm_map = {
            "https://example.invalid/imf-fandd/feed.xml": fake_resp(200, text=published_xml),
            imf_fandd.CROSSREF_API: fake_resp(200, json_data=CROSSREF_PAYLOAD),
            imf_fandd.SITEMAP_INDEX: fake_resp(200, text=SITEMAP_INDEX_XML),
            "https://www.elibrary.imf.org/sitemap/IMFSG/2026/12/ISSUE-1.xml": fake_resp(200, text=DEC_ISSUE_XML),
            "https://www.elibrary.imf.org/sitemap/IMFSG/2026/12/ARTICLE-1.xml": fake_resp(200, text=dec_art_xml),
            "https://www.elibrary.imf.org/sitemap/IMFSG/2026/03/ISSUE-1.xml": fake_resp(404),
            "https://www.elibrary.imf.org/sitemap/IMFSG/2026/03/ARTICLE-1.xml": fake_resp(200, text=MAR_ARTICLE_XML),
        }
        session2 = MagicMock()
        session2.get.side_effect = lambda url, **kw: warm_map[url]

        with (
            patch.object(imf_fandd, "OUT_DIR", self.tmp),
            patch.object(imf_fandd, "PUBLISHED_BASE_URL", "https://example.invalid"),
        ):
            self.assertEqual(imf_fandd.run(session2), 0)

        with open(feed_path, encoding="utf-8") as handle:
            repaired_xml = handle.read()
        root = ET.fromstring(repaired_xml)
        newest = root.findall("./channel/item")[0]
        self.assertEqual(newest.findtext("pubDate"), custom_pub)
        self.assertIn("Editor's Letter: Central Banking", newest.findtext(CONTENT_TAG))

    def test_transient_crossref_failure_keeps_published_feed(self):
        existing_feed = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
            "<title>t</title><item><title>Old</title><link>https://www.elibrary.imf.org/x</link>"
            '<guid isPermaLink="true">https://www.elibrary.imf.org/x</guid>'
            "<pubDate>Mon, 30 Nov 2026 22:05:06 +0000</pubDate>"
            "<description>d</description><content:encoded><![CDATA[<p>Body</p>]]></content:encoded>"
            "</item></channel></rss>"
        )
        session = MagicMock()
        session.get.side_effect = lambda url, **kw: (
            fake_resp(200, text=existing_feed) if "feed.xml" in url else fake_resp(503)
        )

        with (
            patch.object(imf_fandd, "OUT_DIR", self.tmp),
            patch.object(imf_fandd, "PUBLISHED_BASE_URL", "https://example.invalid"),
            patch.object(imf_fandd, "RETRIES", 0),
        ):
            self.assertEqual(imf_fandd.run(session), 0)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "imf-fandd", "feed.xml")))

    def test_cold_start_crossref_failure_returns_nonzero(self):
        session = MagicMock()
        session.get.return_value = fake_resp(503)
        with (
            patch.object(imf_fandd, "OUT_DIR", self.tmp),
            patch.object(imf_fandd, "PUBLISHED_BASE_URL", ""),
            patch.object(imf_fandd, "RETRIES", 0),
        ):
            self.assertEqual(imf_fandd.run(session), 1)


if __name__ == "__main__":
    unittest.main()
