#!/usr/bin/env python3
"""PSA publications: __NEXT_DATA__ parse, date ordering, fetch pacing, and failure signalling."""
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch

import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import psa

NOW = dt.datetime(2026, 12, 8, 18, 0, tzinfo=psa.IST)


def make_next_html(publications: list[dict]) -> str:
    payload = {
        "props": {
            "pageProps": {
                "pageData": {
                    "publications": {
                        "publications": publications,
                    }
                }
            }
        }
    }
    return f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></body></html>'


def response(status: int = 200, text: str = "", encoding: str = "utf-8") -> Mock:
    return Mock(status_code=status, text=text, apparent_encoding=encoding)


class TestParsePublications(unittest.TestCase):
    def test_normalizes_relative_and_absolute_urls(self):
        page = make_next_html(
            [
                {
                    "nid": 11046,
                    "title": "Understanding R&D & Innovation",
                    "url": "/publication/understanding-rd/11046",
                    "created": "Dec 08 2026",
                    "pdfFile": "https://www.psa.gov.in/CMS/web/sites/default/files/2026-12/rd.pdf",
                    "image": {
                        "url": "/CMS/web/sites/default/files/publication/rd.jpeg",
                        "alt": "R&D cover",
                    },
                },
                {
                    "nid": 2364,
                    "title": "National Strategy for AI",
                    "url": "/publication/ai/2364",
                    "created": "Jun 01 2018",
                    "pdfFile": "/CMS/web/sites/default/files/publication/ai.pdf",
                    "image": None,
                },
                {
                    "nid": 2364,
                    "title": "Duplicate",
                    "url": "/publication/ai/2364",
                    "created": "Jun 01 2018",
                    "pdfFile": "/CMS/web/sites/default/files/publication/ai.pdf",
                },
            ]
        )
        items = psa.parse_publications(page)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["link"], "https://www.psa.gov.in/publication/understanding-rd/11046")
        self.assertEqual(items[0]["image_url"], "https://www.psa.gov.in/CMS/web/sites/default/files/publication/rd.jpeg")
        self.assertEqual(items[0]["image_alt"], "R&D cover")
        self.assertEqual(items[1]["pdf_url"], "https://www.psa.gov.in/CMS/web/sites/default/files/publication/ai.pdf")
        self.assertEqual(items[1]["image_url"], "")

    def test_missing_or_malformed_next_data_returns_empty(self):
        for bad in ["<html></html>", '<script id="__NEXT_DATA__">{bad</script>', make_next_html([])]:
            with self.subTest(bad=bad[:30]):
                self.assertEqual(psa.parse_publications(bad), [])


class TestParseCreatedDate(unittest.TestCase):
    def test_same_day_items_preserve_listing_order(self):
        first = psa.parse_created_date("Dec 08 2026", 0, NOW)
        second = psa.parse_created_date("Dec 08 2026", 1, NOW)
        self.assertGreater(first, second)

    def test_future_or_invalid_date_is_clamped(self):
        future = psa.parse_created_date("Dec 25 2026", 0, NOW)
        invalid = psa.parse_created_date("not a date", 2, NOW)
        self.assertLessEqual(future, NOW)
        self.assertEqual(invalid, NOW - dt.timedelta(seconds=2))


class TestFetchPacing(unittest.TestCase):
    def test_connect_and_read_timeouts_are_split(self):
        session = Mock()
        session.get.return_value = response(text="<html/>")
        psa.fetch(session, "https://www.psa.gov.in/publications")
        timeout = session.get.call_args.kwargs["timeout"]
        self.assertEqual(timeout, (psa.CONNECT_TIMEOUT, psa.TIMEOUT))

    def test_retries_transient_errors_but_not_404(self):
        session = Mock()
        session.get.side_effect = [
            requests.ReadTimeout("timed out"),
            response(text="<html>ok</html>"),
        ]
        with patch.object(psa, "RETRIES", 1), patch("feeds.psa.time.sleep") as mock_sleep:
            self.assertEqual(psa.fetch(session, "u"), "<html>ok</html>")
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(mock_sleep.call_count, 1)

        session.reset_mock()
        session.get.side_effect = None
        session.get.return_value = response(status=404)
        with patch.object(psa, "RETRIES", 2), patch("feeds.psa.time.sleep") as mock_sleep:
            self.assertIsNone(psa.fetch(session, "u"))
        self.assertEqual(session.get.call_count, 1)
        mock_sleep.assert_not_called()


class TestRunPublications(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_writes_valid_rss_with_enclosure(self):
        page = make_next_html(
            [
                {
                    "nid": 11046,
                    "title": "Report A",
                    "url": "/publication/report-a/11046",
                    "created": "Dec 08 2026",
                    "pdfFile": "/CMS/web/sites/default/files/2026-12/a.pdf",
                    "image": {"url": "/CMS/web/sites/default/files/publication/a.jpeg", "alt": "Cover A"},
                }
            ]
        )
        session = Mock()
        session.get.return_value = response(text=page)
        with patch.object(psa, "OUT_DIR", self.tmp), patch.object(psa, "PUBLISHED_BASE_URL", ""):
            kept, ok = psa.run_publications(session, NOW)
        self.assertTrue(ok)
        self.assertEqual(kept, 1)
        xml_path = os.path.join(self.tmp, "psa-publications", "feed.xml")
        root = ET.parse(xml_path).getroot()
        item = root.find("./channel/item")
        self.assertIsNotNone(item)
        self.assertEqual(item.findtext("title"), "Report A")
        enc = item.find("enclosure")
        self.assertIsNotNone(enc)
        self.assertEqual(enc.attrib["type"], "application/pdf")
        self.assertEqual(enc.attrib["url"], "https://www.psa.gov.in/CMS/web/sites/default/files/2026-12/a.pdf")

    def test_empty_parse_signals_failure_and_exits_nonzero(self):
        session = Mock()
        session.get.return_value = response(text="<html>redesigned</html>")
        with (
            patch.object(psa, "make_session", return_value=session),
            patch.object(psa, "OUT_DIR", self.tmp),
            patch.object(psa, "PUBLISHED_BASE_URL", ""),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            rc = psa.main()
        self.assertEqual(rc, 1)

    def test_unreachable_listing_keeps_merged_history(self):
        existing_xml = (
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<item><title>Old</title><link>https://www.psa.gov.in/publication/old/1</link>"
            "<pubDate>Mon, 01 Jan 2024 12:00:00 +0530</pubDate></item>"
            "</channel></rss>"
        )
        session = Mock()
        session.get.side_effect = [
            response(text=existing_xml),
            response(status=503),
        ]
        with (
            patch.object(psa, "OUT_DIR", self.tmp),
            patch.object(psa, "PUBLISHED_BASE_URL", "https://example.invalid"),
            patch.object(psa, "RETRIES", 0),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            kept, ok = psa.run_publications(session, NOW)
        self.assertTrue(ok)
        self.assertEqual(kept, 1)


if __name__ == "__main__":
    unittest.main()
