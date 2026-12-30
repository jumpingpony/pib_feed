#!/usr/bin/env python3
"""ThePrint: feed keys, promo stripping, item rendering, byline resolution."""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import theprint

POST = {
    "id": 3060655,
    "date": "2026-10-03T00:11:44",
    "link": "https://theprint.in/50-word-edit/some-piece/3060655/",
    "title": {"rendered": "India and Pakistan have shaken hands"},
    "content": {"rendered": "<p>Fifty words.</p>"},
}


class TestFeedKeys(unittest.TestCase):
    def test_keys_match_inoreader_subscriptions(self):
        # Renaming a key silently empties a subscription; this pins the set.
        self.assertEqual(
            {feed["key"] for feed in theprint.FEEDS},
            {
                "theprint-national-interest",
                "theprint-essential",
                "theprint-50-word-edit",
                "theprint-diplomacy",
                "theprint-past-forward",
                "theprint-opinion",
            },
        )


class TestBodySanitizing(unittest.TestCase):
    def test_strips_promos_and_attributes_but_keeps_attribution(self):
        raw = (
            '<p><span style="font-weight: 400;">Opening <strong class="ep-highlight">word</strong>.</span></p>'
            '<p><em><strong>Also Read:</strong> <a href="https://theprint.in/x/">Related piece</a></em></p>'
            "<hr />"
            "<p>&nbsp;</p>"
            '<figure><img src="https://staticprintenglish.theprint.in/a.jpg" width="800" height="400" />'
            "<figcaption>A caption</figcaption></figure>"
            "<p><i>Disclaimer: This report is auto generated.</i></p>"
            "<p>Edited by Test Editor</p>"
        )
        body = theprint.sanitize_body(raw)

        self.assertIn("Opening <strong>word</strong>.", body)
        self.assertNotIn("Also Read", body)
        self.assertNotIn("Disclaimer", body)
        self.assertIn("Edited by Test Editor", body)  # attribution is kept
        self.assertNotIn("style=", body.replace('style="max-width:100%;height:auto;"', ""))
        self.assertNotIn("class=", body)
        self.assertNotIn("<hr", body)
        self.assertIn(
            '<figure><img src="https://staticprintenglish.theprint.in/a.jpg" alt="" '
            'style="max-width:100%;height:auto;" /><figcaption>A caption</figcaption></figure>',
            body,
        )


class TestItemRendering(unittest.TestCase):
    def test_item_guid_and_body_roundtrip(self):
        item = theprint.render_item(POST)
        self.assertIn("<title>India and Pakistan have shaken hands</title>", item)
        self.assertIn(
            '<guid isPermaLink="true">https://theprint.in/50-word-edit/some-piece/3060655/</guid>',
            item,
        )
        self.assertIn(
            "<content:encoded><![CDATA[<p>Fifty words.</p>]]></content:encoded>", item
        )
        match = theprint.GUID_ID_RE.search(POST["link"])
        self.assertIsNotNone(match)
        self.assertEqual(int(match.group(1)), 3060655)

    def test_author_and_bio_lead_the_body(self):
        item = theprint.render_item(POST, "Shekhar Gupta", "Editor-in-Chief.")

        self.assertIn("<dc:creator>Shekhar Gupta</dc:creator>", item)
        self.assertIn(
            "<content:encoded><![CDATA[<p><strong>Shekhar Gupta</strong></p>\n"
            "<p><em>Editor-in-Chief.</em></p>\n<p>Fifty words.</p>]]></content:encoded>",
            item,
        )
        xml = theprint.build_feed(theprint.FEEDS[0], {1: item})
        self.assertIn('xmlns:dc="http://purl.org/dc/elements/1.1/"', xml)


class TestAuthorResolution(unittest.TestCase):
    def test_primary_author_only(self):
        # The REST `coauthors` field lists internal contributors the site never
        # prints, so resolving it would add names readers do not see.
        users = {24: {"name": "Shekhar Gupta", "description": "Editor-in-Chief of ThePrint."}}
        post = {"author": 24, "coauthors": [10186]}

        with patch("feeds.theprint.fetch_user", side_effect=lambda s, uid: users[uid]), patch(
            "feeds.theprint.USER_DELAY", 0
        ):
            name, bio = theprint.resolve_author(MagicMock(), post, {})

        self.assertEqual((name, bio), ("Shekhar Gupta", "Editor-in-Chief of ThePrint."))

    def test_post_without_author_has_no_byline(self):
        self.assertEqual(theprint.resolve_author(MagicMock(), {"author": 0}, {}), ("", ""))


SAMPLE_TDB_HTML = """<!doctype html>
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[
  {"@type":"Article","headline":"Reform &amp; Growth","datePublished":"2026-12-29T08:00:00+05:30"},
  {"@type":"Person","name":"Test Author","description":"Senior Editor at ThePrint."}
]}
</script>
</head><body>
<div class="tdb_single_content">
  <div class="tdb-block-inner td-fix-index">
    <div class="code-block code-block-45"><div class="conversion-box">Stay updated with ThePrint:</div></div>
    <div id="postexcerpt"><p><p>First paragraph with <a href="https://theprint-in.translate.goog/india/x/?_x_tr_sl=auto&_x_tr_tl=en">relayed link</a>.</p>
    <div class="code-block code-block-5"><div id="vdo_ai_div"></div></div>
    <div class="third-para"><p><p>Third paragraph.</p><button class="ap-m-clip-expand">Show Full Article</button></div></div>
    <div id="postcontent"><p><p><em><strong>Also Read:</strong> <a href="https://theprint.in/a/1/">Noise</a></em></p>
    <h3><strong>Heading</strong></h3>
    <p>Final paragraph.</p><p>(Edited by Copy Desk)</p></div>
  </div>
</div>
</body></html>
"""


class TestHtmlAndSitemapDiscovery(unittest.TestCase):
    def test_parses_tdb_body_strips_noise_and_keeps_jsonld_meta(self):
        parsed = theprint.parse_article_html(
            SAMPLE_TDB_HTML,
            "https://theprint.in/opinion/reform-and-growth/3139000/",
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["id"], 3139000)
        self.assertEqual(parsed["title"], "Reform & Growth")
        self.assertEqual(parsed["author"], "Test Author")
        self.assertEqual(parsed["bio"], "Senior Editor at ThePrint.")
        self.assertIn("First paragraph", parsed["body"])
        self.assertIn('href="https://theprint.in/india/x/"', parsed["body"])
        self.assertIn("Third paragraph.", parsed["body"])
        self.assertIn("<h3><strong>Heading</strong></h3>", parsed["body"])
        self.assertIn("Final paragraph.", parsed["body"])
        self.assertIn("(Edited by Copy Desk)", parsed["body"])
        for noise in ("Stay updated with ThePrint", "Show Full Article", "Also Read"):
            self.assertNotIn(noise, parsed["body"])

    def test_detects_cloudflare_challenge(self):
        self.assertTrue(theprint.is_challenged("<!DOCTYPE html><html><head><title>Just a moment…</title>"))
        self.assertFalse(theprint.is_challenged("<?xml version='1.0'?><urlset/>"))

    def test_skips_known_title_and_decodes_new_gnews_item(self):
        rss_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            "<item><title>Already Here - ThePrint</title><link>https://news.google.com/rss/articles/OLD</link>"
            "<pubDate>Tue, 29 Dec 2026 08:00:00 GMT</pubDate></item>"
            "<item><title>Brand New Column - ThePrint</title><link>https://news.google.com/rss/articles/NEW</link>"
            "<pubDate>Tue, 29 Dec 2026 09:00:00 GMT</pubDate></item>"
            "</channel></rss>"
        ).encode("utf-8")
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=200, text=rss_xml.decode("utf-8"), content=rss_xml)
        feed = theprint.FEEDS[0]
        cutoff = theprint.dt.datetime(2026, 12, 1, tzinfo=theprint.IST)
        with patch.object(theprint, "DELAY", 0), patch(
            "feeds.theprint.decode_gnews_url",
            return_value="https://theprint.in/national-interest/brand-new/3139999/",
        ) as mock_dec:
            urls = theprint.discover_gnews_section(
                session,
                feed,
                existing_ids=set(),
                existing_titles={theprint.normalize_title_key("Already Here")},
                cutoff=cutoff,
            )
        self.assertEqual(urls, ["https://theprint.in/national-interest/brand-new/3139999/"])
        self.assertEqual(mock_dec.call_count, 1)

    def test_decodes_newest_gnews_items_first_under_cap(self):
        rss_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            "<item><title>Older - ThePrint</title><link>https://news.google.com/rss/articles/OLDER</link>"
            "<pubDate>Tue, 22 Dec 2026 08:00:00 GMT</pubDate></item>"
            "<item><title>Newer - ThePrint</title><link>https://news.google.com/rss/articles/NEWER</link>"
            "<pubDate>Tue, 29 Dec 2026 08:00:00 GMT</pubDate></item>"
            "</channel></rss>"
        ).encode("utf-8")
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=200, text=rss_xml.decode("utf-8"), content=rss_xml)
        cutoff = theprint.dt.datetime(2026, 12, 1, tzinfo=theprint.IST)
        with patch.object(theprint, "DELAY", 0), patch.object(
            theprint, "GNEWS_DECODE_MAX", 1
        ), patch(
            "feeds.theprint.decode_gnews_url",
            return_value="https://theprint.in/national-interest/newer/3139998/",
        ) as mock_dec:
            urls = theprint.discover_gnews_section(
                session, theprint.FEEDS[0], set(), set(), cutoff
            )
        self.assertEqual(urls, ["https://theprint.in/national-interest/newer/3139998/"])
        mock_dec.assert_called_once_with(session, "https://news.google.com/rss/articles/NEWER")


if __name__ == "__main__":
    unittest.main()
