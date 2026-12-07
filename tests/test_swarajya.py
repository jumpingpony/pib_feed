#!/usr/bin/env python3
"""Swarajya: feed keys, classification, Quintype card rendering, merge/repair."""
import datetime as dt
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from feeds import swarajya

NOW_MS = int(dt.datetime(2026, 12, 7, 10, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
DAY_MS = 86400 * 1000


def make_story(
    *,
    sid: str = "uuid-1",
    slug: str = "business/test-story",
    sections: list[str] | None = None,
    tags: list[str] | None = None,
    first_ms: int = NOW_MS,
    pub_ms: int | None = None,
) -> dict:
    return {
        "id": sid,
        "slug": slug,
        "url": f"https://swarajyamag.com/{slug}",
        "headline": "Test Headline",
        "sections": [{"slug": s} for s in (sections or [])],
        "tags": [{"slug": t} for t in (tags or [])],
        "first-published-at": first_ms,
        "published-at": pub_ms if pub_ms is not None else first_ms,
    }


FULL_STORY = {
    "id": "uuid-full",
    "slug": "business/embraer-story",
    "url": "https://swarajyamag.com/business/embraer-story",
    "headline": "What India Can Learn From Embraer",
    "subheadline": None,
    "first-published-at": NOW_MS,
    "published-at": NOW_MS,
    "authors": [
        {
            "name": "Raghavan S Rao",
            "bio": "Raghavan S Rao writes on industry and manufacturing.",
        }
    ],
    "hero-image-s3-key": "swarajya/2026-12-07/hero.jpg",
    "hero-image-caption": "Lead caption",
    "cards": [
        {
            "story-elements": [
                {"type": "text", "subtype": "summary", "text": "<p><em>Standfirst summary.</em></p>"},
                {"type": "text", "subtype": None, "text": "<p>Opening paragraph with ]]> token.</p>"},
                {"type": "title", "subtype": None, "text": "Subheading Here"},
                {
                    "type": "text",
                    "subtype": "quote",
                    "text": "",
                    "metadata": {"content": "Quoted insight from source."},
                },
                {
                    "type": "image",
                    "subtype": None,
                    "image-s3-key": "swarajya/2026-12-07/inline.jpg",
                    "title": "Inline chart caption",
                },
                {
                    "type": "youtube-video",
                    "subtype": None,
                    "url": "https://www.youtube.com/watch?v=O91kw7CXjvc",
                },
                {"type": "audio", "subtype": None, "url": "https://example.invalid/pod.mp3"},
                {
                    "type": "text",
                    "subtype": None,
                    "text": (
                        "<p>Also Read: Promo link</p>"
                        "<script>bad()</script>"
                        '<iframe src="https://open.spotify.com/embed/episode/abc"></iframe>'
                        '<iframe src="https://www.youtube.com/embed/xyz12345"></iframe>'
                        "<p>Closing paragraph.</p>"
                    ),
                },
            ]
        }
    ],
}


class TestFeedKeys(unittest.TestCase):
    def test_feed_keys_are_exact_contract(self):
        self.assertEqual(
            {f["key"] for f in swarajya.FEEDS},
            {"swarajya-commentary", "swarajya-news-brief"},
        )


class TestClassification(unittest.TestCase):
    def test_story_routing_and_exclusions(self):
        cases = [
            ("commentary", make_story(sections=["business", "commentary"]), "swarajya-commentary"),
            ("standalone ideas", make_story(sections=["ideas"]), "swarajya-commentary"),
            ("standalone state", make_story(sections=["uttar-pradesh"]), "swarajya-commentary"),
            ("news brief", make_story(sections=["infrastructure", "news-brief"]), "swarajya-news-brief"),
            ("news brief only", make_story(sections=["news-brief"]), "swarajya-news-brief"),
            (
                "culture news brief stays in brief",
                make_story(sections=["culture", "news-brief"]),
                "swarajya-news-brief",
            ),
            ("sharp newsletter dropped", make_story(sections=["newsletters"]), None),
            (
                "sunday digest dropped even with commentary",
                make_story(sections=["newsletters", "commentary"], tags=["sunday-digest"]),
                None,
            ),
            (
                "sunday digest slug dropped",
                make_story(slug="newsletters/sunday-digest-test", sections=["commentary"]),
                None,
            ),
            ("announcement dropped", make_story(sections=["announcements"]), None),
            ("sponsored dropped", make_story(sections=["sponsored"]), None),
            (
                "bulk republish dropped",
                make_story(first_ms=NOW_MS - 30 * DAY_MS, pub_ms=NOW_MS),
                None,
            ),
        ]
        for label, story, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(swarajya.classify_feed(story), expected)


class TestRendering(unittest.TestCase):
    def test_renders_full_story_cards_images_and_embeds(self):
        item = swarajya.render_item(FULL_STORY)

        self.assertIn("<title>What India Can Learn From Embraer</title>", item)
        self.assertIn("<dc:creator>Raghavan S Rao</dc:creator>", item)
        self.assertIn("<p><strong>Raghavan S Rao</strong></p>", item)
        self.assertIn("<p><em>Raghavan S Rao writes on industry and manufacturing.</em></p>", item)
        self.assertIn("<p><em>Standfirst summary.</em></p>", item)
        self.assertIn("<description>Standfirst summary.</description>", item)
        self.assertIn(
            '<figure><img src="https://media.assettype.com/swarajya/2026-12-07/hero.jpg" '
            'alt="Lead caption" style="max-width:100%;height:auto;" />'
            "<figcaption>Lead caption</figcaption></figure>",
            item,
        )
        self.assertIn("<h3>Subheading Here</h3>", item)
        self.assertIn("<blockquote>Quoted insight from source.</blockquote>", item)
        self.assertIn(
            '<figure><img src="https://media.assettype.com/swarajya/2026-12-07/inline.jpg" '
            'alt="Inline chart caption" style="max-width:100%;height:auto;" />'
            "<figcaption>Inline chart caption</figcaption></figure>",
            item,
        )
        self.assertIn('<p><a href="https://www.youtube.com/watch?v=O91kw7CXjvc">Watch on YouTube</a></p>', item)
        self.assertIn('<p><a href="https://www.youtube.com/watch?v=xyz12345">Watch on YouTube</a></p>', item)
        self.assertNotIn("spotify.com", item)
        self.assertNotIn("pod.mp3", item)
        self.assertNotIn("<script", item)
        self.assertNotIn("Also Read:", item)
        self.assertIn("]]]]><![CDATA[>", item)
        self.assertIn("Closing paragraph.", item)

    def test_hero_not_duplicated_when_matching_first_inline_image(self):
        story = {
            **FULL_STORY,
            "cards": [
                {
                    "story-elements": [
                        {
                            "type": "image",
                            "image-s3-key": "swarajya/2026-12-07/hero.jpg",
                            "title": "Same photo",
                        },
                        {"type": "text", "text": "<p>Body paragraph.</p>"},
                    ]
                }
            ],
        }
        item = swarajya.render_item(story)
        self.assertEqual(item.count("swarajya/2026-12-07/hero.jpg"), 1)

    def test_multi_author_omits_single_bio(self):
        story = {
            **FULL_STORY,
            "authors": [
                {"name": "Author One", "bio": "Bio one."},
                {"name": "Author Two", "bio": "Bio two."},
            ],
        }
        item = swarajya.render_item(story)
        self.assertIn("<dc:creator>Author One, Author Two</dc:creator>", item)
        self.assertIn("<p><strong>Author One, Author Two</strong></p>", item)
        self.assertNotIn("Bio one.", item)


class TestMergeAndRepair(unittest.TestCase):
    def test_build_feed_orders_newest_first_and_repairs_stub(self):
        older_stub = swarajya.render_item(
            {
                "id": "old",
                "slug": "business/old",
                "headline": "Old",
                "first-published-at": NOW_MS - DAY_MS,
                "cards": [],
            }
        )
        self.assertTrue(swarajya.needs_repair(older_stub))
        healthy = swarajya.render_item(FULL_STORY)
        self.assertFalse(swarajya.needs_repair(healthy))

        xml, count = swarajya.build_feed(
            swarajya.FEEDS[0],
            {"https://swarajyamag.com/a": older_stub, "https://swarajyamag.com/b": healthy},
        )
        self.assertEqual(count, 2)
        self.assertLess(xml.index("What India Can Learn From Embraer"), xml.index("<title>Old</title>"))

    def test_run_feed_repairs_newest_stub_preserving_date(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        stub = swarajya.render_item(
            {
                "id": "uuid-full",
                "slug": "business/embraer-story",
                "headline": "What India Can Learn From Embraer",
                "first-published-at": NOW_MS - 2 * DAY_MS,
                "cards": [],
            }
        )
        existing = {"https://swarajyamag.com/business/embraer-story": stub}
        cand = make_story(sid="uuid-full", slug="business/embraer-story", sections=["commentary"])

        with patch.object(swarajya, "OUT_DIR", tmp), patch(
            "feeds.swarajya._fetch_full_story", return_value=FULL_STORY
        ):
            rc = swarajya.run_feed(MagicMock(), swarajya.FEEDS[0], [cand], existing)

        self.assertEqual(rc, 0)
        repaired = existing["https://swarajyamag.com/business/embraer-story"]
        self.assertFalse(swarajya.needs_repair(repaired))
        self.assertIn("Closing paragraph.", repaired)
        # Preserved original pubDate (2 days earlier, not overwritten by FULL_STORY NOW_MS)
        self.assertIn("05 Dec 2026", repaired)


if __name__ == "__main__":
    unittest.main()
