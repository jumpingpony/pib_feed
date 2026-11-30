#!/usr/bin/env python3
"""Supreme Court Observer: bounded pagination, REST/HTML extraction, XML output."""
import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import scobserver

UTC = dt.timezone.utc
IST = scobserver.IST
BASE_NOW = dt.datetime(2026, 11, 29, 12, tzinfo=UTC)
CUTOFF = BASE_NOW - dt.timedelta(days=730)


def json_response(payload, total_pages: int = 1, status: int = 200) -> Mock:
    resp = Mock(status_code=status, headers={"X-WP-TotalPages": str(total_pages)})
    resp.json.return_value = payload
    return resp


def html_response(text: str, status: int = 200) -> Mock:
    return Mock(status_code=status, text=text, headers={})


def rest_post(
    slug: str,
    hours_ago: int,
    *,
    title: str | None = None,
    link: str | None = None,
    excerpt: str = "Case overview.",
    yoast_desc: str = "",
    content: str = "",
    modified_hours_ago: int | None = None,
    terms: list[str] | None = None,
) -> dict:
    pub = BASE_NOW - dt.timedelta(hours=hours_ago)
    mod = pub if modified_hours_ago is None else BASE_NOW - dt.timedelta(hours=modified_hours_ago)
    raw: dict = {
        "link": link or f"https://www.scobserver.in/journal/{slug}/",
        "title": {"rendered": title if title is not None else f"Title {slug}"},
        "date_gmt": pub.strftime("%Y-%m-%dT%H:%M:%S"),
        "modified_gmt": mod.strftime("%Y-%m-%dT%H:%M:%S"),
        "excerpt": {"rendered": f"<p>{excerpt}</p>" if excerpt else ""},
        "content": {"rendered": content},
    }
    if yoast_desc:
        raw["yoast_head_json"] = {"description": yoast_desc}
    if terms:
        raw["_embedded"] = {"wp:term": [[{"name": name} for name in terms]]}
    return raw


class TestCollectPagination(unittest.TestCase):
    def setUp(self):
        self.feed = {
            "key": "scobserver-journal-full",
            "rest_base": "journal",
            "title": "Journal",
            "desc": "Desc",
            "full": True,
            "detail": "journal",
            "max_items": 3,
        }

    def test_steady_state_stops_after_unchanged_first_page(self):
        batch = [rest_post(f"p{i}", i * 10) for i in range(1, 4)]
        known = {
            post["link"].rstrip("/"): BASE_NOW - dt.timedelta(hours=(i + 1) * 10)
            for i, post in enumerate(batch)
        }
        session = Mock()
        session.get.return_value = json_response(batch, total_pages=4)

        items = scobserver.collect(session, self.feed, CUTOFF, known)

        self.assertEqual(items, [])
        self.assertEqual(session.get.call_count, 1)

    def test_warm_capped_feed_stops_at_max_items_floor_instead_of_two_year_walk(self):
        # Known history already holds 3 items (hours_ago=10, 20, 30). One new
        # item arrives on page 1; items older than the 3rd newest item (page 2+)
        # cannot survive [:max_items] and must not trigger extra page walks or fetches.
        p_new = rest_post("new", 1)
        p1 = rest_post("k1", 10)
        p2 = rest_post("k2", 20)
        p3 = rest_post("k3", 30)
        p_old1 = rest_post("dropped-1", 40)
        p_old2 = rest_post("dropped-2", 50)
        p_page3 = rest_post("page3", 100)

        known = {
            post["link"].rstrip("/"): scobserver._item_date(self.feed, post)
            for post in (p1, p2, p3)
        }
        session = Mock()
        session.get.side_effect = [
            json_response([p_new, p1, p2], total_pages=3),
            json_response([p3, p_old1, p_old2], total_pages=3),
            json_response([p_page3], total_pages=3),
        ]

        items = scobserver.collect(session, self.feed, CUTOFF, known)

        self.assertEqual([item["title"] for item in items], ["Title new"])
        self.assertEqual(session.get.call_count, 2)

    def test_cold_start_stops_once_max_items_slots_are_filled(self):
        pages = [
            json_response([rest_post(f"a{i}", i) for i in (1, 2)], total_pages=3),
            json_response([rest_post(f"b{i}", i) for i in (3, 4)], total_pages=3),
            json_response([rest_post(f"c{i}", i) for i in (5, 6)], total_pages=3),
        ]
        session = Mock()
        session.get.side_effect = pages

        items = scobserver.collect(session, self.feed, CUTOFF, {})

        self.assertEqual(len(items), 3)
        self.assertEqual(session.get.call_count, 2)

    def test_partial_history_fills_remaining_slots_across_pages(self):
        # E.g. run 1 cached only 1 item; page 1 adds 1 new item (still < max_items=3),
        # so collection advances to page 2 and stops once the 3rd slot fills.
        p_new = rest_post("p0", 1)
        p1 = rest_post("p1", 10)
        p2 = rest_post("p2", 20)
        p3 = rest_post("p3", 30)
        p4 = rest_post("p4", 40)
        known = {p1["link"].rstrip("/"): scobserver._item_date(self.feed, p1)}
        session = Mock()
        session.get.side_effect = [
            json_response([p_new, p1], total_pages=3),
            json_response([p2, p3, p4], total_pages=3),
        ]

        items = scobserver.collect(session, self.feed, CUTOFF, known)

        self.assertEqual([i["title"] for i in items], ["Title p0", "Title p2"])
        self.assertEqual(session.get.call_count, 2)

    def test_modified_ordered_cases_collects_resurfaced_older_case_until_cutoff(self):
        cases_feed = dict(scobserver.FEEDS[0], max_items=500)
        existing = rest_post(
            "existing-case",
            hours_ago=9000,
            modified_hours_ago=2,
            link="https://www.scobserver.in/cases/existing-case/",
        )
        expired = rest_post(
            "expired-case",
            hours_ago=20000,
            modified_hours_ago=18000,
            link="https://www.scobserver.in/cases/expired-case/",
        )
        known = {existing["link"].rstrip("/"): BASE_NOW - dt.timedelta(days=5)}
        session = Mock()
        session.get.return_value = json_response([existing, expired], total_pages=2)

        items = scobserver.collect(session, cases_feed, CUTOFF, known)

        self.assertEqual([i["title"] for i in items], ["Title existing-case"])
        self.assertEqual(session.get.call_count, 1)

    def test_handles_trailing_slash_variants_and_terminal_responses(self):
        post = rest_post("same", 5, link="https://www.scobserver.in/journal/same")
        known = {"https://www.scobserver.in/journal/same": scobserver._item_date(self.feed, post)}
        session = Mock()
        session.get.side_effect = [json_response([post], total_pages=2), html_response("", status=404)]
        self.assertEqual(scobserver.collect(session, self.feed, CUTOFF, known), [])


class TestRestConversionAndHtmlExtraction(unittest.TestCase):
    def test_cases_prefers_yoast_then_excerpt_and_handles_empty_upstream_case(self):
        cases_feed = scobserver.FEEDS[0]
        cases = {
            "yoast": (
                rest_post("y", 1, link="https://www.scobserver.in/cases/y/", yoast_desc="Yoast summary", excerpt="Excerpt", terms=["Privacy"]),
                "<p>Yoast summary</p>",
                "Tags: Privacy",
            ),
            "excerpt": (
                rest_post("e", 1, link="https://www.scobserver.in/cases/e/", excerpt="Excerpt & more"),
                "<p>Excerpt &amp; more</p>",
                "",
            ),
            "empty upstream": (
                rest_post("agnipath", 1, link="https://www.scobserver.in/cases/agnipath/", excerpt=""),
                "Read on Supreme Court Observer",
                "",
            ),
        }
        for label, (raw, expected_text, expected_tag) in cases.items():
            with self.subTest(case=label):
                item = scobserver.rest_to_item(cases_feed, raw)
                self.assertIsNotNone(item)
                self.assertIn(expected_text, item["body_html"])
                if expected_tag:
                    self.assertIn(expected_tag, item["body_html"])
                xml = scobserver.render_item(item)
                self.assertIn("<content:encoded><![CDATA[", xml)
                self.assertTrue(item["body_html"].strip())

    def test_detail_feeds_do_not_waste_work_rendering_pre_fetch_rest_body(self):
        journal_feed = scobserver.FEEDS[1]
        raw = rest_post("j", 2, content="<p>Huge ignored body</p>", yoast_desc="Yoast", terms=["Court"])
        item = scobserver.rest_to_item(journal_feed, raw)
        self.assertEqual(item["body_html"], "")
        self.assertEqual(item["terms"], ["Court"])

    def test_extract_journal_strips_header_scripts_and_related_block(self):
        page = (
            '<div class="single-journal__main-content wrap">'
            '<p class="single-journal__category">CAT</p>'
            '<h1 class="single-journal__title">Title</h1>'
            '<p class="single-journal__author-date">Author</p>'
            '<div class="single-journal__summary"><p>Deck</p></div>'
            "<script>bad()</script><p>Real body paragraph.</p>"
            '<div class="single-journal__related-articles">Related</div>'
        )
        extracted = scobserver.extract_journal(page)
        self.assertEqual(extracted, "<p>Real body paragraph.</p>")

    def test_extract_report_keeps_intro_and_strips_inline_noise(self):
        page = (
            '<div class="single-reports__body__main-content">'
            '<div class="single-reports__intro"><p>Intro context.</p></div>'
            "<style>.x{}</style><p>Hearing notes.</p>"
            "<!-- .single-reports__body__main-content --><div>Footer</div>"
        )
        extracted = scobserver.extract_report(page)
        self.assertIn("Intro context.", extracted)
        self.assertIn("Hearing notes.", extracted)
        self.assertNotIn("<style>", extracted)
        self.assertNotIn("Footer", extracted)


class TestDetailFetchingAndFiltering(unittest.TestCase):
    def test_attach_details_honors_detail_max_and_drops_short_or_failed_items(self):
        long_prose = " ".join(["argument"] * 85)
        ok_html = f'<div class="single-journal__main-content wrap"><p>{long_prose}</p><!-- .single-journal__body -->'
        short_html = '<div class="single-journal__main-content wrap"><p>Too short.</p><!-- .single-journal__body -->'
        fresh = [
            {"link": "https://www.scobserver.in/journal/1/", "title": "1", "date": BASE_NOW, "terms": ["TagA"]},
            {"link": "https://www.scobserver.in/journal/2/", "title": "2", "date": BASE_NOW, "terms": []},
            {"link": "https://www.scobserver.in/journal/3/", "title": "3", "date": BASE_NOW, "terms": []},
        ]
        session = Mock()
        session.get.side_effect = [html_response(ok_html), html_response(short_html)]
        with patch.object(scobserver, "DETAIL_MAX", 2), patch.object(
            scobserver, "DETAIL_DELAY", 0.0
        ), patch.object(scobserver, "DETAIL_WORKERS", 1):
            kept = scobserver.attach_details(session, scobserver.FEEDS[1], fresh)

        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["link"], "https://www.scobserver.in/journal/1/")
        self.assertIn("Original Publication Date:", kept[0]["body_html"])
        self.assertIn("Tags: TagA", kept[0]["body_html"])
        self.assertEqual(session.get.call_count, 2)


class TestTimestampsXmlAndRunFeed(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.out, True)

    def test_rest_timestamp_prefers_gmt_utc_and_falls_back_to_ist(self):
        with_gmt = {"date_gmt": "2026-11-20T06:00:00", "date": "2026-11-20T11:30:00"}
        only_local = {"date": "2026-11-20T11:30:00"}
        self.assertEqual(scobserver._parse_rest_timestamp(with_gmt, "date").tzinfo, UTC)
        parsed_local = scobserver._parse_rest_timestamp(only_local, "date")
        self.assertEqual(parsed_local.tzinfo, IST)

    def test_xml_safety_and_descending_feed_trim(self):
        art = {
            "link": "https://www.scobserver.in/cases/x/",
            "title": "X\x0b",
            "date": BASE_NOW,
            "body_html": "<p>Text ]]> \ufffe end</p>",
            "terms": ["Law"],
        }
        rendered = scobserver.render_item(art)
        self.assertNotIn("\x0b", rendered)
        self.assertNotIn("\ufffe", rendered)
        self.assertIn("]]]]><![CDATA[>", rendered)

        feed = dict(scobserver.FEEDS[0], max_items=1)
        older = BASE_NOW - dt.timedelta(days=2)
        items = {
            "https://www.scobserver.in/cases/old": (older, "<item><title>old</title></item>"),
            "https://www.scobserver.in/cases/x": (BASE_NOW, rendered),
        }
        xml, kept = scobserver.build_feed(feed, items)
        self.assertEqual(kept, 1)
        self.assertIn("https://www.scobserver.in/cases/x/", xml)
        self.assertNotIn(">old<", xml)

    def test_run_feed_retains_published_window_and_dedups_trailing_slash(self):
        feed = dict(scobserver.FEEDS[0], max_items=10)
        published_url = "https://www.scobserver.in/cases/one"
        old_item = scobserver.render_item(
            {"link": published_url, "title": "Old", "date": BASE_NOW - dt.timedelta(days=5), "body_html": "<p>Old</p>", "terms": []}
        )
        expired_item = scobserver.render_item(
            {"link": "https://www.scobserver.in/cases/expired/", "title": "Expired", "date": BASE_NOW - dt.timedelta(days=900), "body_html": "<p>Old</p>", "terms": []}
        )
        rss = f"<rss><channel>{old_item}{expired_item}</channel></rss>"
        updated_post = rest_post(
            "one",
            hours_ago=2,
            link="https://www.scobserver.in/cases/one/",
            yoast_desc="Fresh summary",
        )
        session = Mock()
        session.get.side_effect = [html_response(rss), json_response([updated_post], total_pages=1)]

        with patch.object(scobserver, "OUT_DIR", self.out), patch.object(
            scobserver, "PUBLISHED_BASE_URL", "https://example.invalid"
        ):
            kept = scobserver.run_feed(session, feed, CUTOFF)

        self.assertEqual(kept, 1)
        with open(os.path.join(self.out, feed["key"], "feed.xml"), encoding="utf-8") as f:
            out_xml = f.read()
        self.assertIn("Fresh summary", out_xml)
        self.assertNotIn("Expired", out_xml)

    def test_load_published_skips_legacy_items_missing_content_encoded(self):
        feed = scobserver.FEEDS[0]
        empty_item = (
            "<item><title>Agnipath</title>"
            "<link>https://www.scobserver.in/cases/agnipath/</link>"
            "<pubDate>Wed, 29 Oct 2025 12:00:00 +0000</pubDate>"
            "<description></description></item>"
        )
        session = Mock()
        session.get.return_value = html_response(f"<rss><channel>{empty_item}</channel></rss>")
        with patch.object(scobserver, "PUBLISHED_BASE_URL", "https://example.invalid"):
            loaded = scobserver.load_published(session, feed, CUTOFF)
        self.assertEqual(loaded, {})


if __name__ == "__main__":
    unittest.main()
