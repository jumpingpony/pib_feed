#!/usr/bin/env python3
"""Build full-text RSS feeds for Swarajya (swarajyamag.com).

Swarajya's built-in /feed and /stories.rss endpoints emit an empty <channel>
with zero items, and per-section RSS routes return 404. The site runs on
Quintype and exposes unauthenticated JSON APIs that GitHub Actions runners can
reach directly:

  /api/v1/search?limit=100&sort=latest-published  discovery across all beats
  /api/v1/stories/<uuid>                          complete story payload

Even subscriber-only ("Swarajya+") articles carry the complete, un-truncated
structured `cards` array, hero image key, timestamps, and author bios in the
story endpoint (the web paywall is purely client-side). Images sit on
media.assettype.com and hotlink directly with HTTP 200.

Two disjoint feeds are produced:

  swarajya-commentary  all original essays, commentary, columns, books,
                       culture, ground reports, and state/policy analysis
                       (excluding news-brief, newsletters, announcements,
                       sponsored posts, and CMS bulk re-saves)
  swarajya-news-brief  full-text feed of Swarajya's daily news-brief desk

Timestamps come from `first-published-at` (converted to IST) so subsequent CMS
metadata edits never reorder or republish old archive articles. Output:
public/<key>/{feed.xml,index.html}, merged with SW_PUBLISHED_BASE_URL.
"""
from __future__ import annotations

import datetime as dt
import html
import os
import re
import sys
import time
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit
from xml.sax.saxutils import escape

import requests

HTTP_OK = 200
HTTP_BAD_REQUEST = 400
HTTP_NOT_FOUND = 404

BASE = "https://swarajyamag.com"
SEARCH_API = f"{BASE}/api/v1/search"
STORY_API = f"{BASE}/api/v1/stories/{{story_id}}"
IMAGE_CDN = "https://media.assettype.com"
SECTION_COMMENTARY_ID = 283
PER_PAGE = 100
AUTHOR_BIO_LEN = 300
SUMMARY_LEN = 500
MIN_BODY_PARAS = 1
REPAIR_WINDOW = 5
# Bulk CMS edits bump `published-at` years after `first-published-at`.
MAX_REPUBLISH_LAG_MS = 7 * 86400 * 1000

UA = os.environ.get(
    "SW_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36",
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# --- global tunables ----------------------------------------------------------
TIMEOUT = int(os.environ.get("SW_TIMEOUT", "30"))
RETRIES = int(os.environ.get("SW_RETRIES", "2"))
OUT_DIR = os.environ.get("SW_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("SW_PUBLISHED_BASE_URL", "").strip().rstrip("/")
DAYS = int(os.environ.get("SW_DAYS", "14"))
MAX_PAGES = int(os.environ.get("SW_MAX_PAGES", "6"))
MAX_FETCH = int(os.environ.get("SW_MAX_FETCH", "120"))
DELAY = float(os.environ.get("SW_DELAY", "0.25"))

FEEDS = [
    {
        "key": "swarajya-commentary",
        "title": "Commentary & Essays - Swarajya",
        "desc": (
            "Unofficial full-text feed of Swarajya longform commentary, essays, "
            "columns, books, culture, and reports."
        ),
        "html": f"{BASE}/section/commentary",
        "max_items": 300,
    },
    {
        "key": "swarajya-news-brief",
        "title": "News Briefs - Swarajya",
        "desc": "Unofficial full-text feed of Swarajya daily news briefs.",
        "html": f"{BASE}/section/news-brief",
        "max_items": 500,
    },
]

EXCLUDED_SECTIONS = frozenset(
    {
        "newsletters",
        "announcements",
        "sponsored",
        "pti-wires",
        "pti-business",
        "pti-nation",
        "pti-sports",
        "pti-international",
        "pti-india",
        "pti-foreign",
        "merchandise",
    }
)

# --- regexes ------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
XML_ILLEGAL_RE = re.compile(
    r"[^\x09\x0a\x0d\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]"
)
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
GUID_RE = re.compile(r"<guid[^>]*>([^<]+)</guid>")
FEEDLINK_RE = re.compile(r"<link>([^<]+)</link>")
PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")
CONTENT_ENCODED_RE = re.compile(
    r"<content:encoded>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</content:encoded>", re.S
)

YT_IFRAME_RE = re.compile(
    r'<iframe\b[^>]*\bsrc=["\'](?:https?:)?//(?:www\.)?'
    r'(?:youtube\.com|youtube-nocookie\.com)/embed/([A-Za-z0-9_-]{6,})[^"\']*["\'][^>]*>.*?</iframe>',
    re.S | re.I,
)
YT_URL_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?v=|embed/|shorts/)|youtu\.be/)([A-Za-z0-9_-]{6,})",
    re.I,
)
STRIP_EMBED_RE = re.compile(
    r"<(script|style|iframe|ins|embed|noscript|audio|video)\b.*?</\1>",
    re.S | re.I,
)
PROMO_RE = re.compile(
    r"^\s*(?:(?:also read|read also|read more|subscribe|sign up|newsletter)\b|"
    r"(?:related|disclaimer)\s*:)",
    re.I,
)
ALLOWED_TAGS = frozenset(
    {
        "p",
        "h2",
        "h3",
        "h4",
        "blockquote",
        "ul",
        "ol",
        "li",
        "a",
        "em",
        "strong",
        "b",
        "i",
        "br",
    }
)


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    """Create a requests session with the project's standard Chrome User-Agent."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": UA,
            "Accept": "application/json, text/html, application/xml;q=0.9, */*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    return session


def fetch_text(session: requests.Session, url: str) -> str | None:
    """GET text with retries; return None on 404 or repeated failure."""
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = session.get(url, timeout=TIMEOUT, allow_redirects=True)
            if r.status_code == HTTP_OK and r.text:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            if r.status_code == HTTP_NOT_FOUND:
                return None
            last = f"HTTP {r.status_code}"
        except requests.RequestException as exc:  # pragma: no cover - network
            last = str(exc)
        if attempt < RETRIES:
            time.sleep(0.5 * (attempt + 1))
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


def fetch_json(
    session: requests.Session, url: str, params: dict | None = None
) -> dict | None:
    """GET JSON with retries; return decoded dict or None."""
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = session.get(url, params=params, timeout=TIMEOUT)
            if r.status_code == HTTP_OK:
                data = r.json()
                return data if isinstance(data, dict) else None
            if r.status_code in (HTTP_BAD_REQUEST, HTTP_NOT_FOUND):
                return None
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as exc:  # pragma: no cover - network
            last = str(exc)
        if attempt < RETRIES:
            time.sleep(0.5 * (attempt + 1))
    if last:
        print(f"  JSON fetch failed {url}: {last}", file=sys.stderr)
    return None


# --- text & url helpers -------------------------------------------------------
def xml_safe(text: str) -> str:
    """Strip characters disallowed in XML 1.0."""
    return XML_ILLEGAL_RE.sub("", text or "")


def cdata(text: str) -> str:
    """Safely prepare HTML for an XML CDATA section."""
    return xml_safe(text).replace("]]>", "]]]]><![CDATA[>")


def clean_text(text: str) -> str:
    """Strip HTML tags, unescape entities, and normalize whitespace."""
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", text or ""))).strip()


def canonical_url(url: str, slug: str = "") -> str:
    """Normalize Swarajya article URLs without query strings or trailing slashes."""
    raw = html.unescape((url or "").strip())
    if not raw and slug:
        raw = f"{BASE}/{slug.lstrip('/')}"
    parsed = urlsplit(raw)
    if not parsed.path:
        return ""
    host = "swarajyamag.com" if parsed.netloc.endswith("swarajyamag.com") else parsed.netloc
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit(("https", host or "swarajyamag.com", path, "", ""))


def media_url(s3_key: str | None = None, url: str | None = None) -> str:
    """Resolve a Quintype image S3 key or URL to a clean https:// CDN URL."""
    key = (s3_key or "").strip().lstrip("/")
    if key:
        return f"{IMAGE_CDN}/{key}"
    raw = html.unescape((url or "").strip())
    if not raw or raw.startswith("data:"):
        return ""
    parsed = urlsplit(raw)
    if not parsed.netloc:
        return ""
    return urlunsplit(("https", parsed.netloc, parsed.path, "", ""))


def youtube_watch_url(raw_url: str) -> str:
    """Normalize YouTube watch/embed/short links to a canonical watch URL."""
    raw = html.unescape((raw_url or "").strip())
    m = YT_URL_RE.search(raw)
    if m:
        return f"https://www.youtube.com/watch?v={m.group(1)}"
    parsed = urlsplit(raw)
    if parsed.scheme in ("http", "https") and "youtube" in parsed.netloc.lower():
        return raw
    return ""


def parse_ms_date(ms: int | float | None) -> dt.datetime | None:
    """Convert Quintype millisecond epoch timestamp to aware IST datetime."""
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc).astimezone(IST)


# --- classification -----------------------------------------------------------
def is_bulk_republish(story: dict) -> bool:
    """True when a CMS edit re-dated an article more than 7 days after creation."""
    first_ms = story.get("first-published-at") or 0
    pub_ms = story.get("published-at") or 0
    return bool(first_ms and pub_ms and (pub_ms - first_ms) > MAX_REPUBLISH_LAG_MS)


def classify_feed(story: dict) -> str | None:
    """Route a Quintype story to swarajya-news-brief, swarajya-commentary, or None."""
    if is_bulk_republish(story):
        return None
    sections = {str(s.get("slug", "")).strip() for s in (story.get("sections") or [])}
    if sections & EXCLUDED_SECTIONS:
        return None
    tags = {str(t.get("slug", "")).strip().lower() for t in (story.get("tags") or [])}
    slug = str(story.get("slug") or "").lower()
    if "sunday-digest" in tags or "sunday-digest" in slug:
        return None
    if "news-brief" in sections:
        return "swarajya-news-brief"
    return "swarajya-commentary"


# --- body sanitization & rendering --------------------------------------------
def _yt_link_html(url: str) -> str:
    watch = youtube_watch_url(url)
    if not watch:
        return ""
    return f'<p><a href="{escape(watch)}">Watch on YouTube</a></p>'


def _drop_promos(fragment: str) -> str:
    def repl(m: re.Match) -> str:
        return "" if PROMO_RE.match(clean_text(m.group(0))) else m.group(0)

    return re.sub(r"<p\b.*?</p>", repl, fragment, flags=re.S | re.I)


def sanitize_html(raw: str) -> str:
    """Clean Quintype HTML fragments, preserving YouTube links and dropping embeds/ads."""
    s = re.sub(r"<!--.*?-->", "", raw or "", flags=re.S)
    s = YT_IFRAME_RE.sub(
        lambda m: _yt_link_html(f"https://www.youtube.com/watch?v={m.group(1)}"), s
    )
    s = STRIP_EMBED_RE.sub("", s)
    s = _drop_promos(s)
    s = re.sub(r"</?span\b[^>]*>", "", s, flags=re.I)
    s = re.sub(r"<(strong|em|b|i|br)\b[^>]*/?>", r"<\1>", s, flags=re.I)
    s = re.sub(r"<br>", "<br />", s, flags=re.I)
    s = re.sub(r"<(p|h2|h3|h4|blockquote|ul|ol|li)\b[^>]*>", r"<\1>", s, flags=re.I)
    s = re.sub(
        r'<a\b[^>]*\bhref=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        lambda m: f'<a href="{escape(html.unescape(m.group(1).strip()))}">{m.group(2)}</a>',
        s,
        flags=re.S | re.I,
    )
    s = re.sub(
        r"</?([a-zA-Z0-9]+)[^>]*>",
        lambda m: m.group(0) if m.group(1).lower() in ALLOWED_TAGS else "",
        s,
    )
    s = re.sub(r"<p>\s*(?:&nbsp;|\s)*</p>", "", s, flags=re.I)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return xml_safe(s.strip())


def render_figure(src: str, caption: str = "", alt: str = "") -> str:
    """Build a responsive <figure> block for a hotlinked image."""
    if not src:
        return ""
    cap_clean = clean_text(caption)
    alt_clean = clean_text(alt) or cap_clean
    cap_html = f"<figcaption>{escape(xml_safe(cap_clean))}</figcaption>" if cap_clean else ""
    return (
        f'<figure><img src="{escape(src)}" alt="{escape(xml_safe(alt_clean))}" '
        f'style="max-width:100%;height:auto;" />{cap_html}</figure>'
    )


def extract_byline(story: dict) -> tuple[str, str]:
    """Return (author_names, single_author_bio) from story JSON."""
    authors = story.get("authors") or []
    names: list[str] = []
    bios: list[str] = []
    for author in authors:
        name = clean_text(str(author.get("name", "")))
        if name and name not in names:
            names.append(name)
            bios.append(clean_text(str(author.get("bio", ""))))
    if not names:
        fallback = clean_text(str(story.get("author-name", "")))
        return fallback, ""
    bio = bios[0] if len(names) == 1 else ""
    if len(bio) > AUTHOR_BIO_LEN:
        bio = bio[:AUTHOR_BIO_LEN].rsplit(" ", 1)[0] + "…"
    return ", ".join(names), bio


def render_cards(story: dict) -> tuple[list[str], str, str | None]:
    """Render story cards to HTML blocks, extracting standfirst and first image URL."""
    blocks: list[str] = []
    standfirst = clean_text(str(story.get("subheadline") or ""))
    first_img: str | None = None

    for card in story.get("cards") or []:
        for el in card.get("story-elements") or []:
            etype = el.get("type")
            subtype = el.get("subtype")

            if etype == "text":
                if subtype == "also-read":
                    continue
                if subtype == "summary":
                    if not standfirst:
                        standfirst = clean_text(str(el.get("text") or ""))
                    continue
                if subtype in ("quote", "blockquote"):
                    raw_q = el.get("text") or (el.get("metadata") or {}).get("content") or ""
                    q_html = sanitize_html(str(raw_q))
                    if q_html:
                        if not q_html.startswith("<blockquote"):
                            q_html = f"<blockquote>{q_html}</blockquote>"
                        blocks.append(q_html)
                    continue
                cleaned = sanitize_html(str(el.get("text") or ""))
                if cleaned:
                    blocks.append(cleaned)
                continue

            if etype == "title":
                title_txt = clean_text(str(el.get("text") or ""))
                if title_txt:
                    blocks.append(f"<h3>{escape(xml_safe(title_txt))}</h3>")
                continue

            if etype == "image":
                src = media_url(el.get("image-s3-key"), el.get("url"))
                if src:
                    if first_img is None:
                        first_img = src
                    cap = str(el.get("title") or el.get("description") or "")
                    alt = str(el.get("image-attribution") or cap)
                    fig = render_figure(src, cap, alt)
                    if fig:
                        blocks.append(fig)
                continue

            if etype == "youtube-video":
                yt_html = _yt_link_html(str(el.get("url") or el.get("embed-url") or ""))
                if yt_html:
                    blocks.append(yt_html)
                continue

    return blocks, standfirst, first_img


def render_item(story: dict, *, pub_override: dt.datetime | None = None) -> str:
    """Render one full Quintype story JSON dict into an RSS <item> block."""
    link = canonical_url(str(story.get("url") or ""), str(story.get("slug") or ""))
    title = clean_text(str(story.get("headline") or ""))
    when = (
        pub_override
        or parse_ms_date(story.get("first-published-at"))
        or parse_ms_date(story.get("published-at"))
        or dt.datetime.now(IST)
    )
    author, bio = extract_byline(story)
    blocks, standfirst, first_img = render_cards(story)

    parts: list[str] = []
    if author:
        parts.append(f"<p><strong>{escape(xml_safe(author))}</strong></p>")
    if bio:
        parts.append(f"<p><em>{escape(xml_safe(bio))}</em></p>")
    if standfirst:
        parts.append(f"<p><em>{escape(xml_safe(standfirst))}</em></p>")

    hero_src = media_url(story.get("hero-image-s3-key"), story.get("hero-image-url"))
    if hero_src and hero_src != first_img:
        hero_fig = render_figure(hero_src, str(story.get("hero-image-caption") or ""))
        if hero_fig:
            parts.append(hero_fig)

    if blocks:
        parts.extend(blocks)
    else:
        parts.append(f'<p><a href="{escape(link)}">Read on swarajyamag.com</a></p>')

    full_body = "\n".join(parts)
    summary = standfirst or clean_text("\n".join(blocks))
    if len(summary) > SUMMARY_LEN:
        summary = summary[:SUMMARY_LEN].rsplit(" ", 1)[0] + "…"
    if not summary:
        summary = title

    creator = f"      <dc:creator>{escape(xml_safe(author))}</dc:creator>\n" if author else ""
    return (
        "    <item>\n"
        f"      <title>{escape(xml_safe(title))}</title>\n"
        f"      <link>{escape(link)}</link>\n"
        f'      <guid isPermaLink="true">{escape(link)}</guid>\n'
        f"{creator}"
        f"      <pubDate>{format_datetime(when)}</pubDate>\n"
        f"      <description>{escape(xml_safe(summary))}</description>\n"
        f"      <content:encoded><![CDATA[{cdata(full_body)}]]></content:encoded>\n"
        "    </item>"
    )


# --- discovery ----------------------------------------------------------------
def _story_dt(story: dict) -> dt.datetime | None:
    return parse_ms_date(story.get("first-published-at")) or parse_ms_date(
        story.get("published-at")
    )


def discover_candidates(
    session: requests.Session,
    existing_by_feed: dict[str, dict[str, str]],
) -> dict[str, list[dict]]:
    """Collect candidate listing dicts keyed by target feed key."""
    candidates: dict[str, list[dict]] = {f["key"]: [] for f in FEEDS}
    seen_ids: set[str] = set()
    cutoff = dt.datetime.now(IST) - dt.timedelta(days=DAYS) if DAYS > 0 else None
    stale_pages = 0

    for page in range(MAX_PAGES):
        payload = fetch_json(
            session,
            SEARCH_API,
            {"limit": PER_PAGE, "offset": page * PER_PAGE, "sort": "latest-published"},
        )
        stories = ((payload or {}).get("results") or {}).get("stories") or []
        if not stories:
            break

        page_new = 0
        page_fresh = 0
        page_past_cutoff = False
        for st in stories:
            sid = str(st.get("id") or "")
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)

            feed_key = classify_feed(st)
            if not feed_key:
                continue

            when = _story_dt(st)
            if cutoff and when and when < cutoff:
                page_past_cutoff = True
                continue

            page_fresh += 1
            link = canonical_url(str(st.get("url") or ""), str(st.get("slug") or ""))
            if not link:
                continue
            st["url"] = link
            candidates[feed_key].append(st)
            if link not in existing_by_feed[feed_key]:
                page_new += 1

        if any(existing_by_feed.values()) and page_new == 0:
            stale_pages += 1
            if stale_pages >= 2:
                break
        elif page_fresh == 0 and page_past_cutoff:
            # All non-republished stories on this page predate the DAYS window.
            stale_pages += 1
            if stale_pages >= 2:
                break
        else:
            stale_pages = 0

        if len(stories) < PER_PAGE:
            break
        if DELAY > 0:
            time.sleep(DELAY)

    # Cold-start commentary backfill so commentary starts deep without paging
    # through hundreds of daily news-brief entries.
    if not existing_by_feed["swarajya-commentary"]:
        payload = fetch_json(
            session,
            SEARCH_API,
            {"section-id": SECTION_COMMENTARY_ID, "limit": PER_PAGE, "sort": "latest-published"},
        )
        for st in ((payload or {}).get("results") or {}).get("stories") or []:
            sid = str(st.get("id") or "")
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)
            if classify_feed(st) != "swarajya-commentary":
                continue
            when = _story_dt(st)
            if cutoff and when and when < cutoff:
                continue
            link = canonical_url(str(st.get("url") or ""), str(st.get("slug") or ""))
            if link:
                st["url"] = link
                candidates["swarajya-commentary"].append(st)

    return candidates


# --- feed I/O & repair --------------------------------------------------------
def _block_key(block: str) -> str | None:
    m = GUID_RE.search(block) or FEEDLINK_RE.search(block)
    return canonical_url(m.group(1)) if m else None


def _block_date(block: str) -> dt.datetime:
    m = PUBDATE_RE.search(block)
    if m:
        try:
            parsed = parsedate_to_datetime(m.group(1).strip())
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
        except (TypeError, ValueError):
            pass
    return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def needs_repair(item_block: str) -> bool:
    """True if stored item fell back to a stub link or lacks body paragraphs."""
    m = CONTENT_ENCODED_RE.search(item_block or "")
    if not m:
        return True
    body = m.group(1)
    if "Read on swarajyamag.com" in body:
        return True
    return len(re.findall(r"<p\b", body, re.I)) < MIN_BODY_PARAS


def load_published(session: requests.Session, key: str) -> dict[str, str]:
    """Load existing RSS items from OUT_DIR or SW_PUBLISHED_BASE_URL."""
    xml = None
    local_path = os.path.join(OUT_DIR, key, "feed.xml")
    if os.path.exists(local_path):
        try:
            with open(local_path, encoding="utf-8") as f:
                xml = f.read()
        except OSError:
            xml = None
    if not xml and PUBLISHED_BASE_URL:
        xml = fetch_text(session, f"{PUBLISHED_BASE_URL}/{key}/feed.xml")
    if not xml:
        return {}

    items: dict[str, str] = {}
    for m in ITEM_RE.finditer(xml):
        block = m.group(0).strip()
        link = _block_key(block)
        if link:
            items[link] = block
    print(f"  {key}: loaded {len(items)} published items")
    return items


def build_feed(feed: dict, items_by_link: dict[str, str]) -> tuple[str, int]:
    """Sort items newest-first, cap at feed['max_items'], and wrap as RSS 2.0."""
    ordered = [
        items_by_link[k]
        for k in sorted(
            items_by_link,
            key=lambda k: (_block_date(items_by_link[k]), k),
            reverse=True,
        )
    ][: feed["max_items"]]
    now = format_datetime(dt.datetime.now(IST))
    self_url = f"{PUBLISHED_BASE_URL}/{feed['key']}/feed.xml" if PUBLISHED_BASE_URL else ""
    atom = (
        f'    <atom:link href="{escape(self_url)}" rel="self" type="application/rss+xml" />\n'
        if self_url
        else ""
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{escape(feed['title'])}</title>\n"
        f"    <link>{escape(feed['html'])}</link>\n"
        f"    <description>{escape(feed['desc'])}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{atom}"
        + "\n".join(ordered)
        + "\n  </channel>\n</rss>\n"
    )
    return xml, len(ordered)


def write_feed(feed: dict, xml: str, count: int) -> None:
    """Write <OUT_DIR>/<key>/feed.xml and index.html."""
    d = os.path.join(OUT_DIR, feed["key"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(xml)
    with open(os.path.join(d, "index.html"), "w", encoding="utf-8") as f:
        f.write(
            "<!doctype html><meta charset='utf-8'>"
            f"<title>{escape(feed['title'])} (unofficial RSS)</title>"
            f"<h1>{escape(feed['title'])} (unofficial)</h1>"
            f"<p>{escape(feed['desc'])}</p>"
            "<p>Subscribe: <a href='feed.xml'>feed.xml</a></p>"
            f"<p>{count} items. Rebuilt automatically.</p>"
        )


def _fetch_full_story(session: requests.Session, story_id: str) -> dict | None:
    if DELAY > 0:
        time.sleep(DELAY)
    data = fetch_json(session, STORY_API.format(story_id=story_id))
    story = (data or {}).get("story")
    return story if isinstance(story, dict) else None


def run_feed(
    session: requests.Session,
    feed: dict,
    candidates: list[dict],
    existing: dict[str, str],
) -> int:
    """Fetch new/broken full stories for one feed, merge history, and write XML."""
    key = feed["key"]
    if not candidates:
        if existing:
            xml, kept = build_feed(feed, existing)
            write_feed(feed, xml, kept)
            print(f"  {key}: no candidates discovered, kept {kept} published items")
            return 0
        print(f"  {key}: no items discovered and no published history", file=sys.stderr)
        return 1

    newest_existing = sorted(
        existing, key=lambda k: (_block_date(existing[k]), k), reverse=True
    )[:REPAIR_WINDOW]
    repair_targets = {k for k in newest_existing if needs_repair(existing[k])}

    added = repaired = fetched = 0
    for st in candidates:
        link = st["url"]
        if link not in existing:
            if fetched >= MAX_FETCH:
                continue
            full = _fetch_full_story(session, str(st["id"]))
            if not full:
                continue
            existing[link] = render_item(full).strip()
            added += 1
            fetched += 1
        elif link in repair_targets:
            if fetched >= MAX_FETCH:
                continue
            full = _fetch_full_story(session, str(st["id"]))
            if not full:
                continue
            orig_date = _block_date(existing[link])
            existing[link] = render_item(full, pub_override=orig_date).strip()
            repaired += 1
            fetched += 1

    if not existing:
        print(f"  {key}: failed to build any items", file=sys.stderr)
        return 1

    xml, kept = build_feed(feed, existing)
    write_feed(feed, xml, kept)
    print(f"  {key}: +{added} new, repaired {repaired}, feed now {kept}")
    return 0


def main() -> int:
    session = make_session()
    existing_by_feed = {f["key"]: load_published(session, f["key"]) for f in FEEDS}
    candidates = discover_candidates(session, existing_by_feed)
    rc = 0
    for feed in FEEDS:
        print(f"[{feed['key']}] ({len(candidates[feed['key']])} candidates)")
        if run_feed(session, feed, candidates[feed["key"]], existing_by_feed[feed["key"]]) != 0:
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
