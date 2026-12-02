#!/usr/bin/env python3
"""Unit tests for the UPSC What's New RSS builder (network-mocked)."""
import datetime as dt
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import upsc

IST = upsc.IST


def wrap_rsc_html(rsc_payload: str) -> str:
    """Wrap an RSC chunk inside a Next.js self.__next_f.push script tag."""
    return (
        "<html><head><title>Union Public Service Commission (UPSC)</title></head><body>"
        f"<script>self.__next_f.push({json.dumps([1, rsc_payload])})</script>"
        "</body></html>"
    )


HOME_PAYLOAD = {
    "latestUpdates": [
        {
            "id": "cG9zdDoyODM3MQ==",
            "title": "Ticker Only Highlight",
            "date": "2026-12-01T11:48:17",
            "description": None,
            "link": "https://www.upsc.gov.in/uploads/2026/12/ticker.pdf",
            "linkHindi": "$undefined",
            "category": ["highlights"],
            "isPinned": True,
        },
        {
            "id": "flagged-group-examinations-22911",
            "title": "Examination Notification: Combined Defence Services Examination (I), 2027",
            "date": "2026-12-02 22:28:18",
            "description": None,
            "link": "/latest-updates/examinations/22911",
            "linkHindi": None,
            "category": ["whats-new"],
            "isPinned": False,
        },
        {
            "id": "flagged-vac-27589-0",
            "title": "Addendum: 03 Posts of Law Officer",
            "date": "2026-10-28 00:00:00",
            "description": "$undefined",
            "link": "https://www.upsc.gov.in/uploads/2026/03/AndmNotice.pdf",
            "linkHindi": "https://www.upsc.gov.in/uploads/2026/03/AndmNotice-Hindi.pdf",
            "category": ["whats-new"],
            "isPinned": False,
        },
        {
            "id": "flagged-vac-27587-0",
            "title": "Addendum: 140 Posts of Assistant Public Prosecutor",
            "date": "2026-10-28 00:00:00",
            "description": "$undefined",
            "link": "https://www.upsc.gov.in/uploads/2026/03/AndmNotice.pdf",
            "linkHindi": "$undefined",
            "category": ["whats-new"],
            "isPinned": False,
        },
        {
            "id": "cG9zdDoyMjgwOQ==",
            "title": "Clarification for Assistant Public Prosecutor & Co",
            "date": "2026-09-18T20:30:18",
            "description": "Corrigendum issued.",
            "link": "https://www.upsc.gov.in/uploads/2026/09/clarification.pdf",
            "linkHindi": "$undefined",
            "category": ["highlights", "whats-new"],
            "isPinned": True,
        },
    ]
}

HOME_HTML = wrap_rsc_html('7:[null,["$","$L2b",null,' + json.dumps(HOME_PAYLOAD) + "]]")

EXAM_DETAIL_HTML = wrap_rsc_html(
    '7:[["$","$L2a",null,'
    + json.dumps(
        {
            "group": {
                "postTitle": "Combined Defence Services Examination (I), 2027",
                "sourceType": "examinations",
                "documentType": "Examination Notification",
                "documents": [
                    {
                        "title": "Notification",
                        "applyOnline": "https://upsconline.nic.in/",
                        "fileUrl": "https://www.upsc.gov.in/uploads/2026/09/Notif-CDSE-I-27-Engl.pdf",
                        "fileUrlHindi": "https://www.upsc.gov.in/uploads/2026/09/Notif-CDSE-I-27-Hindi.pdf",
                        "fileSize": 1215380,
                        "fileSizeHindi": 1779163,
                    }
                ],
            }
        }
    )
    + "]]"
)


class TestWhatsNewParsing(unittest.TestCase):
    def test_tracks_only_whats_new_and_keeps_shared_pdf_notices_distinct(self):
        items = upsc.parse_whats_new(HOME_HTML)
        self.assertEqual(len(items), 4)
        titles = [i["title"] for i in items]
        self.assertNotIn("Ticker Only Highlight", titles)
        self.assertIn("Clarification for Assistant Public Prosecutor & Co", titles)
        self.assertEqual(
            [i["guid"] for i in items if "Addendum:" in i["title"]],
            ["flagged-vac-27589-0", "flagged-vac-27587-0"],
        )

    def test_resolves_relative_links_and_drops_undefined_sentinels(self):
        items = upsc.parse_whats_new(HOME_HTML)
        by_id = {i["guid"]: i for i in items}
        exam = by_id["flagged-group-examinations-22911"]
        self.assertEqual(exam["link"], "https://www.upsc.gov.in/latest-updates/examinations/22911")
        self.assertEqual(exam["link_hindi"], "")
        self.assertEqual(exam["description"], "")

        addm = by_id["flagged-vac-27587-0"]
        self.assertEqual(addm["link_hindi"], "")
        self.assertEqual(addm["description"], "")


class TestDates(unittest.TestCase):
    def test_parses_upsc_naive_ist_and_aware_timestamps(self):
        cases = {
            "2026-12-02 22:28:18": dt.datetime(2026, 12, 2, 22, 28, 18, tzinfo=IST),
            "2026-11-18T14:44:23": dt.datetime(2026, 11, 18, 14, 44, 23, tzinfo=IST),
            "2026-12-02T12:50:35+00:00": dt.datetime(2026, 12, 2, 18, 20, 35, tzinfo=IST),
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(upsc.parse_date(raw), expected)


class TestDetailAndRouting(unittest.TestCase):
    def test_is_detail_page_routes(self):
        cases = {
            "https://www.upsc.gov.in/latest-updates/examinations/22911": True,
            "https://www.upsc.gov.in/uploads/2026/12/notice.pdf": False,
            "https://www.upsc.gov.in/home/": False,
            "https://upsconline.nic.in/": False,
            "": False,
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(upsc.is_detail_page(url), expected)

    def test_parse_exam_detail_extracts_pdfs_sizes_and_apply_link(self):
        detail = upsc.parse_exam_detail(EXAM_DETAIL_HTML)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["post_title"], "Combined Defence Services Examination (I), 2027")
        self.assertEqual(detail["doc_type"], "Examination Notification")
        doc = detail["docs"][0]
        self.assertEqual(doc["pdf"], "https://www.upsc.gov.in/uploads/2026/09/Notif-CDSE-I-27-Engl.pdf")
        self.assertEqual(doc["pdf_hindi"], "https://www.upsc.gov.in/uploads/2026/09/Notif-CDSE-I-27-Hindi.pdf")
        self.assertEqual(doc["size"], "1.16 MB")
        self.assertEqual(doc["apply_online"], "https://upsconline.nic.in/")


class TestCollectAndRender(unittest.TestCase):
    def test_collect_fetches_only_new_detail_pages(self):
        session = MagicMock()
        with patch.object(upsc, "fetch_text", side_effect=[HOME_HTML, EXAM_DETAIL_HTML]) as mock_fetch:
            items = upsc.collect(session, set())
        self.assertEqual(mock_fetch.call_count, 2)
        exam = next(i for i in items if i["guid"] == "flagged-group-examinations-22911")
        self.assertIn("detail", exam)

        with patch.object(upsc, "fetch_text", return_value=HOME_HTML) as mock_fetch:
            upsc.collect(session, {"flagged-group-examinations-22911"})
        self.assertEqual(mock_fetch.call_count, 1)

    def test_collect_returns_none_when_home_unavailable(self):
        session = MagicMock()
        with patch.object(upsc, "fetch_text", return_value=None):
            self.assertIsNone(upsc.collect(session, set()))

    def test_render_item_handles_detail_pdf_and_text_only_shapes(self):
        detail = upsc.parse_exam_detail(EXAM_DETAIL_HTML)
        exam_item = {
            "guid": "flagged-group-examinations-22911",
            "title": "Examination Notification: Combined Defence Services Examination (I), 2027",
            "date": dt.datetime(2026, 12, 2, 22, 28, 18, tzinfo=IST),
            "description": "",
            "link": "https://www.upsc.gov.in/latest-updates/examinations/22911",
            "link_hindi": "",
            "detail": detail,
        }
        xml = upsc.render_item(exam_item)
        self.assertIn('<enclosure url="https://www.upsc.gov.in/uploads/2026/09/Notif-CDSE-I-27-Engl.pdf"', xml)
        self.assertIn("Apply Online", xml)
        self.assertIn("1.16 MB", xml)
        self.assertIn("<category>Examination Notification</category>", xml)

        text_only = {
            "guid": "text-1",
            "title": "Face Authentication Notice",
            "date": dt.datetime(2026, 12, 2, 10, 0, tzinfo=IST),
            "description": "Mandatory at venue.",
            "link": "",
            "link_hindi": "",
        }
        text_xml = upsc.render_item(text_only)
        self.assertIn("<link>https://www.upsc.gov.in/home/</link>", text_xml)
        self.assertNotIn("<enclosure", text_xml)
        self.assertIn("Mandatory at venue.", text_xml)

    def test_build_feed_sorts_newest_first(self):
        merged = {
            "older": ("<item>old</item>", dt.datetime(2026, 10, 1, tzinfo=IST)),
            "newer": ("<item>new</item>", dt.datetime(2026, 12, 2, tzinfo=IST)),
        }
        xml, count = upsc.build_feed(merged)
        self.assertEqual(count, 2)
        self.assertLess(xml.index("<item>new</item>"), xml.index("<item>old</item>"))


if __name__ == "__main__":
    unittest.main()
