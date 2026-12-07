#!/usr/bin/env python3
"""Unit tests for The Financial Express Opinion RSS builder (network-mocked)."""
import datetime as dt
import os
import shutil
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import financialexpress as fe

CONTENT_TAG = "{http://purl.org/rss/1.0/modules/content/}encoded"
DC_CREATOR_TAG = "{http://purl.org/dc/elements/1.1/}creator"

SAMPLE_ARTICLE_HTML = """<!doctype html>
<html>
<head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "NewsArticle",
  "headline": "The thick skin of a peeled grape",
  "description": "Full standfirst from JSON-LD and heading.",
  "author": [{"@type": "Person", "name": "Shyamal Majumdar", "url": "https://www.financialexpress.com/author/shyamal-majumdar/"}],
  "associatedMedia": {
    "@type": "ImageObject",
    "url": "https://images.financialexpressdigital.com/2026/12/hero.png",
    "caption": "Boardrooms and Press Boxes."
  }
}
</script>
</head>
<body>
<h1 class="heading-three mb-2">The thick skin of a peeled grape</h1>
<h2 class="heading-four font-medium mb-2">Full standfirst from heading.</h2>
<div class="written_box font-sm font-medium one-line-author-meta">
  <div class="color-grey mb-2">
    <div class="author-link ie_custom_theme_multiple_authors">
      Written by
      <span id="author-link" class="author-link">
        <a href="https://www-financialexpress-com.translate.goog/author/shyamal-majumdar/?_x_tr_sl=auto&amp;_x_tr_tl=en&amp;_x_tr_hl=en">Shyamal Majumdar</a>
      </span>
    </div>
  </div>
  <div class="updated flex capitalize">
    <time datetime="2026-12-06T20:20:50+05:30">December 6, 2026 20:20 IST</time>
  </div>
</div>
<figure class="my-2 post-featured-image nt-image-overlay-featured">
  <img src="https://images.financialexpressdigital.com/2026/12/hero.png?w=1024" alt="Boardrooms" width="670" height="377">
  <figcaption class="font-sm mt-2">Boardrooms and Press Boxes.</figcaption>
</figure>
</body>
</html>"""

SAMPLE_GUEST_HTML = """<!doctype html>
<html>
<head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "NewsArticle",
  "description": "Guest piece summary.",
  "author": [{"@type": "Person", "name": "Guest", "url": "https://www.financialexpress.com/author/guest/"}]
}
</script>
</head>
<body>
<div class="written_box font-sm font-medium one-line-author-meta">
  <div class="color-grey mb-2"> </div>
  <div class="updated flex capitalize"><time>Dec 3, 2026</time></div>
</div>
<div id="pcl-full-content" class="pcl-container">
  <p class="wp-block-paragraph">First fallback paragraph from HTML.</p>
  <div class="container-wall-exclusive">
    <p class="wp-block-paragraph">Second fallback paragraph inside exclusive wrapper.</p>
  </div>
</div>
<div class="article_bottom"></div>
</body>
</html>"""

SAMPLE_AUTHOR_HTML = """<!doctype html>
<html>
<head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@graph": {
    "@type": "Person",
    "name": "Shyamal Majumdar",
    "description": "### About Shyamal Majumdar\\r\\n\\r\\nShyamal Majumdar is the **Editor of Financial Express**, covering Indian business."
  }
}
</script>
</head>
<body><div id="half-bio">Fallback bio&#8230;Read More</div></body>
</html>"""


class TestUrlAndMediaHelpers(unittest.TestCase):
    def test_relay_rewrites_only_financialexpress_hosts(self):
        cases = [
            (
                "https://www.financialexpress.com/wp-json/wp/v2/posts",
                {"categories": 4520},
                "https://www-financialexpress-com.translate.goog/wp-json/wp/v2/posts",
                {"categories": 4520, **fe.TRANSLATE_PARAMS},
            ),
            (
                "https://financialexpress.com/opinion/slug/123/",
                None,
                "https://www-financialexpress-com.translate.goog/opinion/slug/123/",
                dict(fe.TRANSLATE_PARAMS),
            ),
            (
                "https://jumpingpony.github.io/pib_feed/financialexpress-opinion/feed.xml",
                None,
                "https://jumpingpony.github.io/pib_feed/financialexpress-opinion/feed.xml",
                {},
            ),
        ]
        for url, extra, exp_url, exp_params in cases:
            with self.subTest(url=url):
                got_url, got_params = fe.relay_url(url, extra)
                self.assertEqual(got_url, exp_url)
                self.assertEqual(got_params, exp_params)

    def test_canonical_and_image_cleaning(self):
        self.assertEqual(
            fe.canonical_url("https://financialexpress.com/opinion/test/123/?ref=articlehyperlinking"),
            "https://www.financialexpress.com/opinion/test/123/",
        )
        self.assertEqual(
            fe.clean_image_url("https://images.financialexpressdigital.com/2026/12/a.png?w=1024"),
            "https://images.financialexpressdigital.com/2026/12/a.png",
        )
        self.assertEqual(
            fe.clean_image_url("https://www.financialexpress.com/wp-content/uploads/2021/12/fe-logo-600.png"),
            "",
        )
        self.assertEqual(fe.clean_image_url("https://example.com/pixel.gif"), "")


class TestSanitization(unittest.TestCase):
    def test_strips_nested_also_read_ads_promos_and_keeps_formatting(self):
        raw = (
            '<p class="wp-block-paragraph"><span style="color:red">First <strong>real</strong> paragraph.</span></p>'
            '<div class="undefined ie-network-also-read"><span class="heading">ALSO READ</span>'
            '<div><a href="https://www.financialexpress.com/opinion/x/1/">Other piece</a></div></div>'
            '<div class="ie-mobile-ad-carousel-wrapper"><div class="ad-bg-container"><div>Ad</div></div></div>'
            '<script>alert(1)</script>'
            '<p><em>ALSO READ: Related link</em></p>'
            '<p>Disclaimer: The views expressed are personal.</p>'
            '<figure class="wp-block-image"><img src="https://images.financialexpressdigital.com/2026/12/chart.png?w=800" width="800" height="450" alt="Chart" />'
            '<figcaption class="cap">Chart caption</figcaption></figure>'
            '<blockquote class="wp-block-quote"><p>Quoted view.</p></blockquote>'
            '<p class="wp-block-paragraph">Closing paragraph.</p>'
        )
        cleaned = fe.sanitize_body(raw)
        self.assertIn("<p>First <strong>real</strong> paragraph.</p>", cleaned)
        self.assertIn("<blockquote><p>Quoted view.</p></blockquote>", cleaned)
        self.assertIn("<p>Closing paragraph.</p>", cleaned)
        self.assertIn(
            '<figure><img src="https://images.financialexpressdigital.com/2026/12/chart.png" '
            'alt="Chart" style="max-width:100%;height:auto;" />'
            "<figcaption>Chart caption</figcaption></figure>",
            cleaned,
        )
        for noise in ("ALSO READ", "Other piece", "Ad", "alert(1)", "Disclaimer", "</div>", "width="):
            with self.subTest(noise=noise):
                self.assertNotIn(noise, cleaned)


class TestAuthorsAndBios(unittest.TestCase):
    def test_extracts_relay_written_box_and_skips_guest(self):
        ld = fe.extract_jsonld_by_type(SAMPLE_ARTICLE_HTML, "NewsArticle")
        self.assertEqual(
            fe.extract_authors(SAMPLE_ARTICLE_HTML, ld),
            [("Shyamal Majumdar", "shyamal-majumdar")],
        )
        guest_ld = fe.extract_jsonld_by_type(SAMPLE_GUEST_HTML, "NewsArticle")
        self.assertEqual(fe.extract_authors(SAMPLE_GUEST_HTML, guest_ld), [])

    def test_inline_byline_extraction_from_bureau_articles(self):
        cases = [
            ("<p><strong>By Ajay Shankar</strong></p>", "Ajay Shankar"),
            (
                "<p><strong>By Ashok Gulati &amp; Ritika Juneja, Respectively Distinguished Professor</strong></p>",
                "Ashok Gulati & Ritika Juneja",
            ),
            (
                "<p><strong>By Sanjeev Sanyal, Satvik Dev, &amp; Payal Sharma. Respectively Member</strong></p>",
                "Sanjeev Sanyal, Satvik Dev, & Payal Sharma",
            ),
            ("<p>Regular opening sentence without byline.</p>", ""),
        ]
        for fragment, expected in cases:
            with self.subTest(fragment=fragment):
                self.assertEqual(fe.extract_inline_byline(fragment), expected)

    def test_bio_strips_markdown_memoizes_and_skips_desk_slugs(self):
        cache: dict[str, str] = {}
        budget = [0]
        with patch("feeds.financialexpress.AUTHOR_DELAY", 0), patch(
            "feeds.financialexpress.fetch_text", return_value=SAMPLE_AUTHOR_HTML
        ) as mock_fetch:
            bio1 = fe.fetch_author_bio(MagicMock(), "shyamal-majumdar", cache, budget)
            bio2 = fe.fetch_author_bio(MagicMock(), "shyamal-majumdar", cache, budget)
            desk_bio = fe.fetch_author_bio(MagicMock(), "fe-bureau", cache, budget)

        self.assertEqual(
            bio1,
            "Shyamal Majumdar is the Editor of Financial Express, covering Indian business.",
        )
        self.assertEqual(bio1, bio2)
        self.assertEqual(desk_bio, "")
        self.assertEqual(mock_fetch.call_count, 1)


class TestPipelineAndRepair(unittest.TestCase):
    def setUp(self):
        self.out_dir = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.out_dir, ignore_errors=True))

    def test_collect_posts_stops_after_two_stale_pages(self):
        page1 = [{"id": 2, "link": "https://www.financialexpress.com/opinion/a/2/"}] * 100
        page2 = [{"id": 1, "link": "https://www.financialexpress.com/opinion/b/1/"}] * 100
        existing = {
            "https://www.financialexpress.com/opinion/a/2/": "<item/>",
            "https://www.financialexpress.com/opinion/b/1/": "<item/>",
        }
        with patch("feeds.financialexpress.DELAY", 0), patch(
            "feeds.financialexpress.fetch_json",
            side_effect=[(200, page1), (200, page2), (200, [])],
        ) as mock_json:
            posts = fe.collect_posts(MagicMock(), existing, max_pages=3)
        self.assertEqual(len(posts), 2)
        self.assertEqual(mock_json.call_count, 2)

    def test_run_writes_full_feed_and_repairs_incomplete_item(self):
        api_posts = [
            {
                "id": 4402819,
                "date": "2026-12-06T20:20:50",
                "link": "https://www.financialexpress.com/opinion/the-thick-skin-of-a-peeled-grape/4402819/",
                "title": {"rendered": "The thick skin of a peeled grape"},
                "content": {
                    "rendered": "<p>First body paragraph.</p><p>Second body paragraph.</p>"
                },
                "excerpt": {"rendered": "<p>Short excerpt</p>"},
                "jetpack_featured_media_url": "https://images.financialexpressdigital.com/2026/12/hero.png",
            },
            {
                "id": 4400347,
                "date": "2026-12-03T07:57:31",
                "link": "https://www.financialexpress.com/opinion/guest-piece/4400347/",
                "title": {"rendered": "Guest piece"},
                "content": {"rendered": ""},
                "excerpt": {"rendered": "<p>Guest piece summary.</p>"},
                "jetpack_featured_media_url": "",
            },
        ]
        stale_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" '
            'xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
            "<item><title>Guest piece</title>"
            "<link>https://www.financialexpress.com/opinion/guest-piece/4400347/</link>"
            '<guid isPermaLink="true">https://www.financialexpress.com/opinion/guest-piece/4400347/</guid>'
            "<pubDate>Thu, 03 Dec 2026 07:57:31 +0530</pubDate>"
            "<description>Guest piece summary.</description>"
            "<content:encoded><![CDATA[<p><a href=\"https://www.financialexpress.com/opinion/guest-piece/4400347/\">Read on financialexpress.com</a></p>]]></content:encoded>"
            "</item></channel></rss>"
        )

        def fake_fetch_text(session, url, route=fe.FetchRoute.DIRECT):
            if url.endswith("/feed.xml"):
                return stale_xml
            if "author/shyamal-majumdar" in url:
                return SAMPLE_AUTHOR_HTML
            if "4402819" in url:
                return SAMPLE_ARTICLE_HTML
            if "4400347" in url:
                return SAMPLE_GUEST_HTML
            return None

        with patch.object(fe, "OUT_DIR", self.out_dir), patch.object(
            fe, "PUBLISHED_BASE_URL", "https://example.github.io/pib_feed"
        ), patch("feeds.financialexpress.DELAY", 0), patch(
            "feeds.financialexpress.AUTHOR_DELAY", 0
        ), patch(
            "feeds.financialexpress.fetch_json", return_value=(200, api_posts)
        ), patch(
            "feeds.financialexpress.fetch_text", side_effect=fake_fetch_text
        ):
            rc = fe.run(MagicMock())

        self.assertEqual(rc, 0)
        feed_path = os.path.join(self.out_dir, "financialexpress-opinion", "feed.xml")
        root = ET.parse(feed_path).getroot()
        items = root.findall("./channel/item")
        self.assertEqual(len(items), 2)

        newest = items[0]
        self.assertEqual(newest.findtext(DC_CREATOR_TAG), "Shyamal Majumdar")
        self.assertEqual(newest.findtext("description"), "Full standfirst from heading.")
        body0 = newest.findtext(CONTENT_TAG) or ""
        self.assertIn("<p><strong>Shyamal Majumdar</strong></p>", body0)
        self.assertIn("<em>Shyamal Majumdar is the Editor of Financial Express", body0)
        self.assertIn("<figcaption>Boardrooms and Press Boxes.</figcaption>", body0)
        self.assertIn("<p>First body paragraph.</p>", body0)

        repaired = items[1]
        self.assertEqual(repaired.findtext("pubDate"), "Thu, 03 Dec 2026 07:57:31 +0530")
        body1 = repaired.findtext(CONTENT_TAG) or ""
        self.assertIn("Second fallback paragraph inside exclusive wrapper.", body1)
        self.assertNotIn("Read on financialexpress.com", body1)

    def test_run_keeps_published_when_source_unavailable(self):
        published_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0" '
            'xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel>'
            "<item><title>Existing</title>"
            "<link>https://www.financialexpress.com/opinion/x/1/</link>"
            "<pubDate>Sun, 06 Dec 2026 20:00:00 +0530</pubDate>"
            "<description>Sum</description>"
            "<content:encoded><![CDATA[<p>One</p><p>Two</p>]]></content:encoded>"
            "</item></channel></rss>"
        )
        with patch.object(fe, "OUT_DIR", self.out_dir), patch.object(
            fe, "PUBLISHED_BASE_URL", "https://example.github.io/pib_feed"
        ), patch("feeds.financialexpress.fetch_text", return_value=published_xml), patch(
            "feeds.financialexpress.fetch_json", return_value=(503, None)
        ):
            rc = fe.run(MagicMock())
        self.assertEqual(rc, 0)
        feed_path = os.path.join(self.out_dir, "financialexpress-opinion", "feed.xml")
        items = ET.parse(feed_path).getroot().findall("./channel/item")
        self.assertEqual(len(items), 1)


if __name__ == "__main__":
    unittest.main()
