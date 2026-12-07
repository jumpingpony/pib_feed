#!/usr/bin/env python3
"""Build a full-text RSS feed of The Financial Express Opinion section.

www.financialexpress.com sits behind CloudFront and rejects GitHub Actions
runner egress with HTTP 403, while Google's translation relay
(www-financialexpress-com.translate.goog) serves both the WordPress REST API
and HTML pages cleanly (same pattern as feeds/indianexpress.py).

Discovery uses WP REST category 4520 (/wp-json/wp/v2/posts?categories=4520),
which carries full clean `content.rendered` HTML bodies and IST timestamps.
The site's paywall is client-side only (premiumStoryContent.js / div.paywall),
so server-side fetches receive complete article bodies. Because WP REST exposes
only internal coauthor slugs and truncated excerpts, new items also fetch their
article HTML via the relay to read the human author byline, un-truncated
standfirst, and featured image caption, plus a memoized one-line bio from
/author/<slug>/ for single named columnists.

Output: public/financialexpress-opinion/{feed.xml,index.html}, merged with the
published copy (FE_PUBLISHED_BASE_URL) so history persists across runs.
"""
from __future__ import annotations

import datetime as dt
import enum
import html
import json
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

BASE = "https://www.financialexpress.com"
RELAY_BASE = os.environ.get(
    "FE_RELAY_BASE", "https://www-financialexpress-com.translate.goog"
).strip().rstrip("/")
TRANSLATE_PARAMS = {"_x_tr_sl": "auto", "_x_tr_tl": "en", "_x_tr_hl": "en"}
CATEGORY_OPINION_ID = 4520
PER_PAGE = 100
FALLBACK_LINK_TEXT = "Read on financialexpress.com"
AUTHOR_BIO_LEN = 300
SUMMARY_LEN = 500
MIN_BODY_PARAS = 2
REPAIR_WINDOW = 5

UA = os.environ.get(
    "FE_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36",
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# --- global tunables ----------------------------------------------------------
TIMEOUT = int(os.environ.get("FE_TIMEOUT", "30"))
RETRIES = int(os.environ.get("FE_RETRIES", "2"))
OUT_DIR = os.environ.get("FE_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("FE_PUBLISHED_BASE_URL", "").strip().rstrip("/")
MAX_FETCH = int(os.environ.get("FE_MAX_FETCH", "60"))
MAX_PAGES = int(os.environ.get("FE_MAX_PAGES", "3"))
MAX_ITEMS = int(os.environ.get("FE_MAX_ITEMS", "300"))
DELAY = float(os.environ.get("FE_DELAY", "0.3"))
AUTHOR_BIO_MAX = int(os.environ.get("FE_AUTHOR_BIO_MAX", "15"))
AUTHOR_DELAY = float(os.environ.get("FE_AUTHOR_DELAY", "0.5"))

FEED = {
    "key": "financialexpress-opinion",
    "title": "Opinion - The Financial Express",
    "desc": "Unofficial full-text feed of The Financial Express Opinion section.",
    "html": f"{BASE}/opinion/",
    "max_items": MAX_ITEMS,
}

# Institutional/generic author slugs without individual bios (and Guest placeholder).
DESK_AUTHOR_SLUGS = frozenset(
    {"fe-bureau", "the-financial-express", "thefinancialexpress", "guest"}
)
BUREAU_AUTHOR_SLUGS = frozenset({"fe-bureau", "guest"})
PLACEHOLDER_SLUGS = frozenset({"guest"})
IGNORED_IMAGE_MARKERS = ("fe-logo", "default-ie", ".gif")

# --- regexes ------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
XML_ILLEGAL_RE = re.compile(
    r"[^\x09\x0a\x0d\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]"
)
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
FEEDLINK_RE = re.compile(r"<link>([^<]+)</link>")
GUID_RE = re.compile(r"<guid[^>]*>([^<]+)</guid>")
PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")
CONTENT_ENCODED_RE = re.compile(
    r"<content:encoded>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</content:encoded>", re.S
)

DIV_TOKEN_RE = re.compile(r"<div\b([^>]*)>|</div>", re.I)
CLASS_ATTR_RE = re.compile(r'\bclass\s*=\s*["\']([^"\']*)["\']', re.I)
STRIP_DIV_CLASSES = (
    "ie-network-also-read",
    "ie-mobile-ad-carousel",
    "ad-bg-container",
    "newspack-ads-blocks-ad-unit",
    "pcl-wrap",
)
STRIP_ELEMENT_RE = re.compile(
    r"<(script|style|iframe|ins|embed|noscript)\b.*?</\1>", re.S | re.I
)
PROMO_RE = re.compile(
    r"^\s*(?:(?:also read|read also|read more|subscribe|sign up|newsletter)\b|(?:related|disclaimer)\s*:)",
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
        "figure",
        "img",
        "figcaption",
    }
)

JSONLD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
WRITTEN_BOX_RE = re.compile(
    r'<div[^>]+class="[^"]*written_box[^"]*"[^>]*>(.*?)<div[^>]+class="[^"]*updated\b',
    re.S | re.I,
)
AUTHOR_ANCHOR_RE = re.compile(
    r'<a\b[^>]*\bhref=["\'][^"\']*/author/([a-z0-9_-]+)/?[^"\']*["\'][^>]*>(.*?)</a>',
    re.S | re.I,
)
AUTHOR_SLUG_RE = re.compile(r"/author/([a-z0-9_-]+)/?", re.I)
STANDFIRST_RE = re.compile(
    r'<h2[^>]+class="[^"]*heading-four[^"]*"[^>]*>(.*?)</h2>', re.S | re.I
)
FEATURED_FIG_RE = re.compile(
    r'<figure[^>]+class="[^"]*post-featured-image[^"]*"[^>]*>(.*?)</figure>',
    re.S | re.I,
)
HALF_BIO_RE = re.compile(r'<div[^>]+id="half-bio"[^>]*>(.*?)</div>', re.S | re.I)
FIRST_P_RE = re.compile(r"<p\b[^>]*>(.*?)</p>", re.S | re.I)
INLINE_BYLINE_RE = re.compile(
    r"^\s*By\s+(.+?)(?:\s*[.,]\s*(?:respectively|former|professor|director|member|fellow|"
    r"chair(?:person|man)?|dean|economist|head|ceo|md|founder|co-founder|writer|"
    r"columnist|senior|managing|associate|assistant|research|advisor|adviser|"
    r"president|vice|secretary|minister|editor|partner|analyst|author)\b.*|$)",
    re.I,
)
PCL_BODY_RE = re.compile(r'<div[^>]+id="pcl-full-content"[^>]*>(.*)', re.S | re.I)
PCL_END_MARKERS = (
    '<div class="article_bottom',
    '<div class="sharethis',
    '<div class="tags-section',
    '<section class="',
    "<!-- /pcl-full-content -->",
)


class FetchRoute(enum.Enum):
    DIRECT = 1
    RELAY = 2


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    """Create a requests session with the project's standard Chrome User-Agent."""
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    return session


def relay_url(url: str, extra_params: dict | None = None) -> tuple[str, dict]:
    """Route Financial Express URLs through RELAY_BASE when configured."""
    params = dict(extra_params or {})
    parsed = urlsplit(url)
    host = parsed.netloc.lower()
    if RELAY_BASE and host in ("www.financialexpress.com", "financialexpress.com"):
        target = f"{RELAY_BASE}{parsed.path}"
        if "translate.goog" in RELAY_BASE:
            params.update(TRANSLATE_PARAMS)
        return target, params
    return url, params


def fetch_text(
    session: requests.Session, url: str, route: FetchRoute = FetchRoute.DIRECT
) -> str | None:
    """GET text with retries; return None on HTTP failure or exception."""
    target, params = relay_url(url) if route == FetchRoute.RELAY else (url, {})
    last = None
    for _ in range(RETRIES + 1):
        try:
            r = session.get(
                target,
                params=params or None,
                timeout=TIMEOUT,
                allow_redirects=True,
            )
            if r.status_code == HTTP_OK and r.text:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            if r.status_code == HTTP_NOT_FOUND:
                return None
            last = f"HTTP {r.status_code}"
        except requests.RequestException as exc:  # pragma: no cover - network
            last = str(exc)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


def fetch_json(
    session: requests.Session, path: str, params: dict
) -> tuple[int, list | dict | None]:
    """GET JSON from WP REST via relay; return (status_code, decoded_payload)."""
    target, req_params = relay_url(f"{BASE}{path}", params)
    last_code = 0
    last_err = None
    for _ in range(RETRIES + 1):
        try:
            r = session.get(target, params=req_params, timeout=TIMEOUT)
            last_code = r.status_code
            if r.status_code == HTTP_OK:
                return HTTP_OK, r.json()
            if r.status_code in (HTTP_BAD_REQUEST, HTTP_NOT_FOUND):
                return r.status_code, None
            last_err = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as exc:
            last_err = str(exc)
    if last_err:
        print(f"  REST fetch failed {path}: {last_err}", file=sys.stderr)
    return last_code, None


# --- text & xml safety --------------------------------------------------------
def xml_safe(text: str) -> str:
    """Strip characters disallowed in XML 1.0."""
    return XML_ILLEGAL_RE.sub("", text or "")


def cdata(text: str) -> str:
    """Safely prepare HTML for an XML CDATA section."""
    return xml_safe(text).replace("]]>", "]]]]><![CDATA[>")


def clean_text(text: str) -> str:
    """Strip HTML tags, unescape entities, and normalize whitespace."""
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", text or ""))).strip()


def canonical_url(url: str) -> str:
    """Normalize Financial Express article URLs without query parameters."""
    parsed = urlsplit(html.unescape((url or "").strip()))
    if not parsed.path:
        return ""
    host = "www.financialexpress.com" if parsed.netloc.endswith("financialexpress.com") else parsed.netloc
    scheme = parsed.scheme or "https"
    return urlunsplit((scheme, host, parsed.path, "", ""))


def clean_image_url(url: str) -> str:
    """Drop WordPress resize query parameters and reject site placeholders."""
    raw = html.unescape((url or "").strip())
    if not raw or raw.startswith("data:"):
        return ""
    low = raw.lower()
    if any(marker in low for marker in IGNORED_IMAGE_MARKERS):
        return ""
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def parse_api_date(value: str) -> dt.datetime | None:
    """Parse WP REST ISO timestamp, assuming IST when naive."""
    try:
        parsed = dt.datetime.fromisoformat((value or "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=IST)


# --- body sanitization --------------------------------------------------------
def _strip_div_blocks(fragment: str, markers: tuple[str, ...]) -> str:
    """Remove balanced <div>...</div> blocks whose class matches any marker."""
    out: list[str] = []
    pos = 0
    depth = 0
    stripping = False
    for m in DIV_TOKEN_RE.finditer(fragment):
        attrs = m.group(1)
        if attrs is not None:
            if stripping:
                depth += 1
                continue
            cls_match = CLASS_ATTR_RE.search(attrs)
            cls_val = cls_match.group(1).lower() if cls_match else ""
            if any(marker in cls_val for marker in markers):
                out.append(fragment[pos : m.start()])
                stripping = True
                depth = 1
        elif stripping:
            depth -= 1
            if depth == 0:
                stripping = False
                pos = m.end()
    if not stripping:
        out.append(fragment[pos:])
    return "".join(out)


def _clean_img(tag: str) -> str:
    """Normalize an <img> tag to responsive full-width markup."""
    m_src = re.search(
        r'\b(?:data-lazy-src|data-src|src)=["\']([^"\']+)["\']', tag, re.I
    )
    if not m_src:
        return ""
    src = clean_image_url(m_src.group(1))
    if not src:
        return ""
    m_alt = re.search(r'\balt=["\']([^"\']*)["\']', tag, re.I)
    alt = escape(html.unescape(m_alt.group(1)).strip()) if m_alt else ""
    return f'<img src="{escape(src)}" alt="{alt}" style="max-width:100%;height:auto;" />'


def _clean_figure(fragment: str) -> str:
    """Normalize a <figure> block to responsive <img> plus optional <figcaption>."""
    img_m = re.search(r"<img\b[^>]*>", fragment, re.I)
    if not img_m:
        return ""
    img_html = _clean_img(img_m.group(0))
    if not img_html:
        return ""
    cap_m = re.search(r"<figcaption[^>]*>(.*?)</figcaption>", fragment, re.S | re.I)
    cap_txt = clean_text(cap_m.group(1)) if cap_m else ""
    cap_html = f"<figcaption>{escape(cap_txt)}</figcaption>" if cap_txt else ""
    return f"<figure>{img_html}{cap_html}</figure>"


def _drop_promos(fragment: str) -> str:
    """Drop standalone promo or boilerplate disclaimer paragraphs."""

    def repl(match: re.Match) -> str:
        text = clean_text(match.group(0))
        return "" if not text or PROMO_RE.match(text) else match.group(0)

    return re.sub(r"<p\b.*?</p>", repl, fragment, flags=re.S | re.I)


def sanitize_body(raw_html: str) -> str:
    """Clean article body HTML into semantic RSS-friendly blocks."""
    s = re.sub(r"<!--.*?-->", "", raw_html or "", flags=re.S)
    s = STRIP_ELEMENT_RE.sub("", s)
    s = _strip_div_blocks(s, STRIP_DIV_CLASSES)
    s = _drop_promos(s)
    s = re.sub(
        r"<figure\b.*?</figure>",
        lambda m: _clean_figure(m.group(0)),
        s,
        flags=re.S | re.I,
    )
    s = re.sub(r"</?(?:span|font|div|section)\b[^>]*>", "", s, flags=re.I)
    s = re.sub(
        r"<(strong|em|b|i|br|figure|figcaption)\b[^>]*>",
        lambda m: f"<{m.group(1).lower()}>",
        s,
        flags=re.I,
    )
    s = re.sub(
        r"<img\b[^>]*>",
        lambda m: _clean_img(m.group(0)),
        s,
        flags=re.I,
    )
    s = re.sub(
        r"<(p|h2|h3|h4|blockquote|ul|ol|li)\b[^>]*>",
        lambda m: f"<{m.group(1).lower()}>",
        s,
        flags=re.I,
    )
    s = re.sub(
        r'<a\b[^>]*\bhref=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        lambda m: f'<a href="{escape(html.unescape(m.group(1)))}">{m.group(2)}</a>',
        s,
        flags=re.S | re.I,
    )
    s = re.sub(
        r"</?([a-zA-Z0-9]+)[^>]*>",
        lambda m: m.group(0) if m.group(1).lower() in ALLOWED_TAGS else "",
        s,
    )
    s = re.sub(r"<hr\b[^>]*/?>", "", s, flags=re.I)
    s = re.sub(r"<p>\s*(?:&nbsp;|\s)*</p>", "", s, flags=re.I)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# --- HTML article & author extraction -----------------------------------------
def extract_jsonld_by_type(page: str, target_type: str) -> dict:
    """Return the first JSON-LD object matching target_type in HTML."""
    for match in JSONLD_RE.finditer(page or ""):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        candidates = data if isinstance(data, list) else [data]
        for obj in list(candidates):
            if isinstance(obj, dict) and isinstance(obj.get("@graph"), (dict, list)):
                graph = obj["@graph"]
                candidates.extend(graph if isinstance(graph, list) else [graph])
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            types = obj.get("@type")
            if types == target_type or (isinstance(types, list) and target_type in types):
                return obj
    return {}


def extract_authors(page: str, news_ld: dict) -> list[tuple[str, str]]:
    """Return [(display_name, slug), ...] from visible byline or NewsArticle JSON-LD."""
    authors: list[tuple[str, str]] = []
    seen_slugs: set[str] = set()

    box = WRITTEN_BOX_RE.search(page or "")
    if box:
        for slug, raw_name in AUTHOR_ANCHOR_RE.findall(box.group(1)):
            slug_norm = slug.strip().lower()
            name = clean_text(raw_name)
            if not name or slug_norm in PLACEHOLDER_SLUGS or slug_norm in seen_slugs:
                continue
            seen_slugs.add(slug_norm)
            authors.append((name, slug_norm))
    if authors:
        return authors

    ld_authors = news_ld.get("author")
    if isinstance(ld_authors, dict):
        ld_authors = [ld_authors]
    if isinstance(ld_authors, list):
        for entry in ld_authors:
            if not isinstance(entry, dict):
                continue
            name = clean_text(str(entry.get("name", "")))
            slug_m = AUTHOR_SLUG_RE.search(str(entry.get("url", "")))
            slug_norm = slug_m.group(1).lower() if slug_m else ""
            if not name or name.lower() in PLACEHOLDER_SLUGS or slug_norm in PLACEHOLDER_SLUGS:
                continue
            if slug_norm and slug_norm in seen_slugs:
                continue
            if slug_norm:
                seen_slugs.add(slug_norm)
            authors.append((name, slug_norm))
    return authors


def clean_bio_text(raw: str) -> str:
    """Normalize Markdown/HTML bio text into a single concise sentence/line."""
    text = html.unescape(raw or "").replace("\r", "\n")
    text = re.sub(r"(?m)^\s*#{1,6}\s+.*$", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"\*{1,3}|_{1,3}", "", text)
    text = re.sub(r"(?:\.\.\.|…)?\s*Read More\s*$", "", text, flags=re.I)
    text = clean_text(text)
    if len(text) < 15 or "read here latest news" in text.lower():
        return ""
    if len(text) > AUTHOR_BIO_LEN:
        text = text[:AUTHOR_BIO_LEN].rsplit(" ", 1)[0] + "…"
    return text


def fetch_author_bio(
    session: requests.Session,
    slug: str,
    cache: dict[str, str],
    budget: list[int],
) -> str:
    """Fetch and memoize a one-line author bio from /author/<slug>/."""
    if not slug or slug in DESK_AUTHOR_SLUGS:
        return ""
    if slug in cache:
        return cache[slug]
    if budget[0] >= AUTHOR_BIO_MAX:
        return ""
    budget[0] += 1
    if AUTHOR_DELAY > 0:
        time.sleep(AUTHOR_DELAY)

    page = fetch_text(session, f"{BASE}/author/{slug}/", route=FetchRoute.RELAY)
    bio = ""
    if page:
        person_ld = extract_jsonld_by_type(page, "Person")
        bio = clean_bio_text(str(person_ld.get("description", "")))
        if not bio:
            half_m = HALF_BIO_RE.search(page)
            if half_m:
                bio = clean_bio_text(half_m.group(1))
    cache[slug] = bio
    return bio


def extract_hero(page: str, news_ld: dict, post: dict) -> tuple[str, str]:
    """Return (hero_image_url, caption) from HTML figure, JSON-LD, or REST fallback."""
    fig_m = FEATURED_FIG_RE.search(page or "")
    if fig_m:
        fig_html = fig_m.group(1)
        src_m = re.search(
            r'<img\b[^>]*\b(?:data-lazy-src|data-src|src)=["\']([^"\']+)["\']',
            fig_html,
            re.I,
        )
        cap_m = re.search(r"<figcaption[^>]*>(.*?)</figcaption>", fig_html, re.S | re.I)
        src = clean_image_url(src_m.group(1)) if src_m else ""
        cap = clean_text(cap_m.group(1)) if cap_m else ""
        if src:
            return src, cap

    media = news_ld.get("associatedMedia")
    if isinstance(media, dict):
        src = clean_image_url(str(media.get("url", "")))
        cap = clean_text(str(media.get("caption", "")))
        if src:
            return src, cap

    fallback = clean_image_url(str(post.get("jetpack_featured_media_url", "")))
    return fallback, ""


def extract_pcl_body(page: str) -> str:
    """Fallback body extraction from <div id='pcl-full-content'> in article HTML."""
    m = PCL_BODY_RE.search(page or "")
    if not m:
        return ""
    chunk = m.group(1)
    end_idx = len(chunk)
    for marker in PCL_END_MARKERS:
        idx = chunk.find(marker)
        if idx != -1 and idx < end_idx:
            end_idx = idx
    return chunk[:end_idx]


def extract_inline_byline(body_html: str) -> str:
    """Extract author name(s) from a leading 'By <Name>...' paragraph when present."""
    first_p = FIRST_P_RE.search(body_html or "")
    if not first_p:
        return ""
    text = clean_text(first_p.group(1))
    if len(text) > 220:
        return ""
    m = INLINE_BYLINE_RE.match(text)
    if not m:
        return ""
    return m.group(1).strip(" .,:;")


def extract_standfirst(page: str, news_ld: dict, body_html: str) -> str:
    """Return full standfirst text, falling back to sanitized body text."""
    m = STANDFIRST_RE.search(page or "")
    summary = clean_text(m.group(1)) if m else ""
    if not summary:
        summary = clean_text(str(news_ld.get("description", "")))
    if not summary:
        summary = clean_text(body_html)
    if len(summary) > SUMMARY_LEN:
        summary = summary[:SUMMARY_LEN].rsplit(" ", 1)[0] + "…"
    return summary


# --- discovery & item construction --------------------------------------------
def collect_posts(
    session: requests.Session, existing: dict[str, str], max_pages: int = MAX_PAGES
) -> list[dict]:
    """Walk WP REST category 4520 newest-first until 2 stale pages or max_pages."""
    posts: list[dict] = []
    seen: set[str] = set()
    stale_pages = 0

    for page in range(1, max_pages + 1):
        status, data = fetch_json(
            session,
            "/wp-json/wp/v2/posts",
            {
                "categories": CATEGORY_OPINION_ID,
                "per_page": PER_PAGE,
                "page": page,
                "_fields": "id,date,link,title,content,excerpt,jetpack_featured_media_url",
            },
        )
        if not isinstance(data, list) or not data:
            if page == 1 and status != HTTP_OK:
                return []
            break

        page_new = 0
        for raw in data:
            link = canonical_url(str(raw.get("link", "")))
            if not link or link in seen:
                continue
            seen.add(link)
            raw["link"] = link
            posts.append(raw)
            if link not in existing:
                page_new += 1

        if existing and page_new == 0:
            stale_pages += 1
            if stale_pages >= 2:
                break
        else:
            stale_pages = 0

        if not existing and len(posts) >= MAX_FETCH:
            break

        if len(data) < PER_PAGE:
            break
        if DELAY > 0:
            time.sleep(DELAY)

    return posts


def needs_repair(item_block: str) -> bool:
    """True if stored item uses fallback link or fewer than MIN_BODY_PARAS paragraphs."""
    m = CONTENT_ENCODED_RE.search(item_block or "")
    if not m:
        return True
    body = m.group(1)
    if FALLBACK_LINK_TEXT in body:
        return True
    return len(re.findall(r"<p\b", body, re.I)) < MIN_BODY_PARAS


def render_item(
    session: requests.Session,
    post: dict,
    bio_cache: dict[str, str],
    bio_budget: list[int],
    *,
    pub_override: dt.datetime | None = None,
) -> str:
    """Enrich one WP REST post from article HTML and render its RSS <item>."""
    link = post["link"]
    title = clean_text((post.get("title") or {}).get("rendered", ""))
    when = pub_override or parse_api_date(str(post.get("date", ""))) or dt.datetime.now(IST)

    if DELAY > 0:
        time.sleep(DELAY)
    page = fetch_text(session, link, route=FetchRoute.RELAY) or ""
    news_ld = extract_jsonld_by_type(page, "NewsArticle") if page else {}

    authors = extract_authors(page, news_ld)
    author_str = ", ".join(name for name, _ in authors)
    bio = ""
    if len(authors) == 1 and authors[0][1]:
        bio = fetch_author_bio(session, authors[0][1], bio_cache, bio_budget)

    raw_body = ((post.get("content") or {}).get("rendered") or "").strip()
    body_html = sanitize_body(raw_body)
    if len(re.findall(r"<p\b", body_html, re.I)) < MIN_BODY_PARAS and page:
        fallback_body = sanitize_body(extract_pcl_body(page))
        if len(re.findall(r"<p\b", fallback_body, re.I)) > len(
            re.findall(r"<p\b", body_html, re.I)
        ):
            body_html = fallback_body

    inline_byline = ""
    if not authors or all(slug in BUREAU_AUTHOR_SLUGS for _, slug in authors):
        inline_byline = extract_inline_byline(body_html)
    if inline_byline:
        author_str = inline_byline
        bio = ""

    hero_url, hero_cap = extract_hero(page, news_ld, post)
    first_img_m = re.search(r'<img\b[^>]*\bsrc="([^"]+)"', body_html)
    first_img = html.unescape(first_img_m.group(1)) if first_img_m else ""

    parts: list[str] = []
    if author_str and not inline_byline:
        parts.append(f"<p><strong>{escape(author_str)}</strong></p>")
    if bio:
        parts.append(f"<p><em>{escape(bio)}</em></p>")
    if hero_url and hero_url != first_img:
        cap_html = f"<figcaption>{escape(hero_cap)}</figcaption>" if hero_cap else ""
        parts.append(
            f'<figure><img src="{escape(hero_url)}" alt="{escape(hero_cap)}" '
            f'style="max-width:100%;height:auto;" />{cap_html}</figure>'
        )
    if body_html:
        parts.append(body_html)
    else:
        parts.append(f'<p><a href="{escape(link)}">{FALLBACK_LINK_TEXT}</a></p>')

    full_body = "\n".join(parts)
    summary = extract_standfirst(page, news_ld, body_html)
    if not summary:
        summary = clean_text((post.get("excerpt") or {}).get("rendered", "")) or title

    creator = f"      <dc:creator>{escape(xml_safe(author_str))}</dc:creator>\n" if author_str else ""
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


# --- feed I/O -----------------------------------------------------------------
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


def load_published(session: requests.Session, key: str) -> dict[str, str]:
    """Load already-published items from FE_PUBLISHED_BASE_URL for history-merge."""
    if not PUBLISHED_BASE_URL:
        return {}
    xml = fetch_text(session, f"{PUBLISHED_BASE_URL}/{key}/feed.xml", route=FetchRoute.DIRECT)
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


def build_feed(items_by_link: dict[str, str]) -> tuple[str, int]:
    """Sort items newest-first, cap at FEED['max_items'], and wrap as RSS 2.0."""
    ordered = [
        items_by_link[k]
        for k in sorted(
            items_by_link,
            key=lambda k: (_block_date(items_by_link[k]), k),
            reverse=True,
        )
    ][: FEED["max_items"]]
    now = format_datetime(dt.datetime.now(IST))
    self_url = f"{PUBLISHED_BASE_URL}/{FEED['key']}/feed.xml" if PUBLISHED_BASE_URL else ""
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
        f"    <title>{escape(FEED['title'])}</title>\n"
        f"    <link>{escape(FEED['html'])}</link>\n"
        f"    <description>{escape(FEED['desc'])}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{atom}"
        + "\n".join(ordered)
        + "\n  </channel>\n</rss>\n"
    )
    return xml, len(ordered)


def write_feed(xml: str, count: int) -> None:
    """Write public/<key>/feed.xml and index.html."""
    d = os.path.join(OUT_DIR, FEED["key"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(xml)
    with open(os.path.join(d, "index.html"), "w", encoding="utf-8") as f:
        f.write(
            "<!doctype html><meta charset='utf-8'>"
            f"<title>{escape(FEED['title'])} (unofficial RSS)</title>"
            f"<h1>{escape(FEED['title'])} (unofficial)</h1>"
            f"<p>{escape(FEED['desc'])}</p>"
            "<p>Subscribe: <a href='feed.xml'>feed.xml</a></p>"
            f"<p>{count} items. Rebuilt automatically.</p>"
        )


def run(session: requests.Session) -> int:
    """Discover new Opinion posts, enrich from HTML, merge history, and write feed."""
    key = FEED["key"]
    print(f"[{key}]")
    existing = load_published(session, key)
    posts = collect_posts(session, existing)

    if not posts:
        if existing:
            xml, kept = build_feed(existing)
            write_feed(xml, kept)
            print(f"  {key}: source unavailable, kept {kept} published items")
            return 0
        print(f"  {key}: no posts discovered and no published history", file=sys.stderr)
        return 1

    newest_existing = sorted(
        existing, key=lambda k: (_block_date(existing[k]), k), reverse=True
    )[:REPAIR_WINDOW]
    repair_targets = {k for k in newest_existing if needs_repair(existing[k])}

    bio_cache: dict[str, str] = {}
    bio_budget = [0]
    added = repaired = fetched = 0

    for post in posts:
        link = post["link"]
        if link not in existing:
            if fetched >= MAX_FETCH:
                continue
            existing[link] = render_item(session, post, bio_cache, bio_budget).strip()
            added += 1
            fetched += 1
        elif link in repair_targets:
            if fetched >= MAX_FETCH:
                continue
            orig_date = _block_date(existing[link])
            existing[link] = render_item(
                session, post, bio_cache, bio_budget, pub_override=orig_date
            ).strip()
            repaired += 1
            fetched += 1

    xml, kept = build_feed(existing)
    write_feed(xml, kept)
    print(f"  {key}: +{added} new, repaired {repaired}, feed now {kept}")
    return 0


def main() -> int:
    session = make_session()
    return run(session)


if __name__ == "__main__":
    raise SystemExit(main())
