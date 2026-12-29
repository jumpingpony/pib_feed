#!/usr/bin/env python3
"""Foreign Affairs Responses: search discovery, HTML body parsing, merge & repair."""
import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import foreignaffairs as fa

MULTI_RESPONSE_HTML = """<!doctype html>
<html><body><article>
<section class="topper">
  <h1 class="topper__title">Is Indian Democracy in Crisis?</h1>
  <h2 class="topper__subtitle">Debating Institutions</h2>
  <h3 class="topper__byline">Author One; Author Two</h3>
  <figure>
    <img class="topper__image" src="data:image/png;base64,AAA"
      alt="Rally photo"
      srcset="https://cdn-live.foreignaffairs.com/small.webp 270w, https://cdn-live.foreignaffairs.com/large.webp 800w, https://cdn-live.foreignaffairs.com/xlarge.webp 1600w" />
    <figcaption>Rally photo Credit / Reuters</figcaption>
  </figure>
</section>
<div class="article-dropcap">
  <div class="article-dropcap--inner">
    <div class="row pt-40 pb-40" id="response-0">
      <div class="col-12">
        <h3 class="heading-s">First Take</h3>
        <h4 class="body-m-smallcaps">Author One</h4>
      </div>
    </div>
    <div class="row justify-between">
      <div class="col-12 col-md-6-base-10">
        <div class="article-dropcap--inner no-colophon">
          <p>First\u00ad paragraph with <a href="/india/essay">internal link</a> and <em>italics</em>.</p>
          <blockquote class="pullquote"><span class="pullquote__text">Duplicate pullquote</span></blockquote>
          <p>Second paragraph.</p>
        </div>
      </div>
      <div class="col-12 col-md-3-base-10">
        <div class="author-about">
          <div class="author-about__description">AUTHOR ONE is a fellow.</div>
          <ul class="author-about__list"><li>More by Author One</li></ul>
        </div>
      </div>
    </div>
    <div class="row pt-40 pb-40" id="response-1">
      <div class="col-12">
        <h3 class="heading-s">Author Two replies:</h3>
        <h4 class="body-m-smallcaps"></h4>
      </div>
    </div>
    <div class="row justify-between">
      <div class="col-12 col-md-6-base-10">
        <div class="article-dropcap--inner">
          <p>Reply paragraph.</p>
        </div>
      </div>
      <div class="col-12 col-md-3-base-10"><div class="author-about"></div></div>
    </div>
    <div class="loading-indicator">Loading...<noscript>Please enable JS.</noscript></div>
  </div>
</div>
<div class="paywall">Subscribe to Foreign Affairs</div>
</article></body></html>
"""

SINGLE_RESPONSE_HTML = """<!doctype html>
<html><body><article>
<div class="article-dropcap">
  <div class="article-dropcap--inner">
    <div>
      <p>Opening argument.</p>
      <h3>Section Heading</h3>
      <blockquote><p>Quoted passage.</p></blockquote>
      <p>Closing argument.</p>
    </div>
    <div class="loading-indicator">Loading...</div>
  </div>
</div>
</article></body></html>
"""


class TestSearchParsing(unittest.TestCase):
    def test_parses_search_hits_and_orders_same_timestamp(self):
        payload = {
            "hits": {
                "hits": [
                    {
                        "_source": {
                            "title": ["First Debate"],
                            "fa_url": ["https://www.foreignaffairs.com/responses/first/"],
                            "field_subtitle": ["First Subtitle"],
                            "field_display_authors": ["Alice; Bob"],
                            "fa_normalized_date": ["2026-12-29T09:00:00Z"],
                        }
                    },
                    {
                        "_source": {
                            "title": ["Second Debate"],
                            "path": ["/responses/second"],
                            "fa_node_deck_copy": ["Deck fallback"],
                            "field_author__title": ["Carol", "Dave"],
                            "fa_normalized_date": ["2026-12-29T09:00:00Z"],
                        }
                    },
                ]
            }
        }
        items = fa.parse_search_hits(payload, base_rank=0)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], "https://www.foreignaffairs.com/responses/first")
        self.assertEqual(items[1]["url"], "https://www.foreignaffairs.com/responses/second")
        self.assertEqual(items[1]["subtitle"], "Deck fallback")
        self.assertEqual(items[1]["authors"], "Carol; Dave")
        self.assertGreater(items[0]["pub_dt"], items[1]["pub_dt"])

    def test_discovery_stops_after_two_stale_pages(self):
        session = Mock()
        hit = lambda idx: {
            "_source": {
                "title": [f"Item {idx}"],
                "path": [f"/responses/item-{idx}"],
                "fa_normalized_date": ["2026-12-01T00:00:00Z"],
            }
        }
        page0 = {"hits": {"hits": [hit(i) for i in range(fa.PER_PAGE)]}}
        page1 = {"hits": {"hits": [hit(i + 30) for i in range(fa.PER_PAGE)]}}
        page2 = {"hits": {"hits": [hit(i + 60) for i in range(fa.PER_PAGE)]}}
        existing = {
            f"https://www.foreignaffairs.com/responses/item-{i}": "<item/>"
            for i in range(90)
        }
        with patch.object(fa, "MAX_PAGES", 5), patch.object(fa, "DELAY", 0), patch.object(
            fa, "post_search", side_effect=[page0, page1, page2]
        ) as mock_post:
            items = fa.discover_candidates(session, existing)
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(len(items), 60)


class TestArticleParsing(unittest.TestCase):
    def test_multi_response_body_preserves_debates_and_strips_noise(self):
        meta = {
            "title": "Is Indian Democracy in Crisis?",
            "subtitle": "Debating Institutions",
            "authors": "Author One; Author Two",
        }
        body, sub, auth = fa.parse_article_html(MULTI_RESPONSE_HTML, meta)
        self.assertEqual(sub, "Debating Institutions")
        self.assertEqual(auth, "Author One; Author Two")
        self.assertIn("https://cdn-live.foreignaffairs.com/large.webp", body)
        self.assertIn('href="https://www.foreignaffairs.com/india/essay"', body)
        self.assertIn("First paragraph", body)
        self.assertIn("<h3>First Take</h3>", body)
        self.assertIn("<h3>Author Two replies:</h3>", body)
        self.assertIn("<em>AUTHOR ONE is a fellow.</em>", body)
        self.assertIn("Reply paragraph.", body)
        for noise in ("Duplicate pullquote", "More by Author One", "Loading...", "Subscribe to Foreign Affairs"):
            self.assertNotIn(noise, body)

    def test_single_response_body_keeps_headings_and_blockquotes(self):
        meta = {"title": "Single", "subtitle": "", "authors": "Solo Author"}
        body, _, _ = fa.parse_article_html(SINGLE_RESPONSE_HTML, meta)
        self.assertIn("<h3>Section Heading</h3>", body)
        self.assertIn("<blockquote>\n<p>Quoted passage.</p>\n</blockquote>", body)
        self.assertIn("<p>Closing argument.</p>", body)
        self.assertNotIn("Loading...", body)


class TestRunFeedAndRepair(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_fetches_new_repairs_stub_and_writes_valid_rss(self):
        stub_meta = {
            "url": "https://www.foreignaffairs.com/responses/old",
            "title": "Old",
            "subtitle": "Old sub",
            "authors": "Old Auth",
            "pub_dt": dt.datetime(2026, 12, 1, 9, 0, tzinfo=fa.IST),
        }
        stub_block = fa.render_item(stub_meta, "<p>Stub only</p>")
        d = os.path.join(self.tmpdir, fa.FEED["key"])
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "feed.xml"), "w", encoding="utf-8") as f:
            f.write(f"<rss><channel>{stub_block}</channel></rss>")

        candidates = [
            {
                "url": "https://www.foreignaffairs.com/responses/new",
                "title": "New Debate",
                "subtitle": "New sub",
                "authors": "New Auth",
                "image_url": "",
                "pub_dt": dt.datetime(2026, 12, 29, 9, 0, tzinfo=fa.IST),
            },
            stub_meta,
        ]

        session = Mock()
        with patch.object(fa, "OUT_DIR", self.tmpdir), patch.object(
            fa, "DELAY", 0
        ), patch.object(fa, "discover_candidates", return_value=candidates), patch.object(
            fa, "fetch_text", side_effect=[MULTI_RESPONSE_HTML, SINGLE_RESPONSE_HTML]
        ):
            rc = fa.run_feed(session)

        self.assertEqual(rc, 0)
        tree = ET.parse(os.path.join(d, "feed.xml"))
        items = tree.findall("./channel/item")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].findtext("title"), "New Debate")
        self.assertEqual(items[1].findtext("pubDate"), "Tue, 01 Dec 2026 09:00:00 +0530")
        ns = {"content": "http://purl.org/rss/1.0/modules/content/"}
        self.assertIn("Opening argument.", items[1].findtext("content:encoded", namespaces=ns))

    def test_no_candidates_and_no_history_returns_nonzero(self):
        session = Mock()
        with patch.object(fa, "OUT_DIR", self.tmpdir), patch.object(
            fa, "discover_candidates", return_value=[]
        ):
            self.assertEqual(fa.run_feed(session), 1)


if __name__ == "__main__":
    unittest.main()
