#!/usr/bin/env python3
"""Build a full-text RSS 2.0 feed for Foreign Affairs Responses (foreignaffairs.com).

foreignaffairs.com/responses returns 404; the live Responses listing is at
/browse/response, which hydrates client-side from the site's Elasticsearch proxy:

    POST https://www.foreignaffairs.com/fa-search.php

filtering `fa_node_type_or_subtype` to `["Response"]`. Each article URL serves
the complete, un-truncated body inside `.article-dropcap--inner` in the raw
HTML (the paywall in `fa_paywall_js/js/paywall.js` is purely client-side).

Responses are published roughly bi-monthly alongside print issues plus occasional
online debates (~6-8 per year). Multi-participant debates carry `response-N`
headers, reply bodies, and contributor bios, all preserved in order; editorial
pullquotes (`blockquote.pullquote`), "More by ..." author link lists, and
noscript/loading placeholders are stripped. Topper and inline lazy-loaded
images resolve from `srcset` onto `cdn-live.foreignaffairs.com` inside
responsive `<figure>` tags.

Output: public/foreignaffairs-responses/{feed.xml,index.html}, merged with
FA_PUBLISHED_BASE_URL so history survives across runs.
"""
from __future__ import annotations

import datetime as dt
import html
import os
import re
import sys
import time
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.sax.saxutils import escape

import requests

HTTP_OK = 200
HTTP_NOT_FOUND = 404

BASE = "https://www.foreignaffairs.com"
SEARCH_API = f"{BASE}/fa-search.php"
BROWSE_URL = f"{BASE}/browse/response"
PER_PAGE = 30
MIN_BODY_PARAS = 1
REPAIR_WINDOW = 5
PREFERRED_IMG_WIDTH = 800

UA = os.environ.get(
    "FA_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36",
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# --- global tunables ----------------------------------------------------------
TIMEOUT = float(os.environ.get("FA_TIMEOUT", "30"))
CONNECT_TIMEOUT = float(os.environ.get("FA_CONNECT_TIMEOUT", "15"))
RETRIES = int(os.environ.get("FA_RETRIES", "2"))
OUT_DIR = os.environ.get("FA_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("FA_PUBLISHED_BASE_URL", "").strip().rstrip("/")
MAX_ITEMS = int(os.environ.get("FA_MAX_ITEMS", "300"))
MAX_PAGES = int(os.environ.get("FA_MAX_PAGES", "3"))
MAX_FETCH = int(os.environ.get("FA_MAX_FETCH", "30"))
DELAY = float(os.environ.get("FA_DELAY", "0.25"))

FEED = {
    "key": "foreignaffairs-responses",
    "title": "Responses - Foreign Affairs",
    "desc": "Unofficial full-text feed of Foreign Affairs Responses debates and replies.",
    "html": BROWSE_URL,
    "max_items": MAX_ITEMS,
}

# --- regexes ------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
INVISIBLE_RE = re.compile(r"[\u00ad\u200b\ufeff]")
XML_ILLEGAL_RE = re.compile(
    r"[^\x09\x0a\x0d\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]"
)
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
GUID_RE = re.compile(r"<guid[^>]*>([^<]+)</guid>")
FEEDLINK_RE = re.compile(r"<link>([^<]+)</link>")
PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")
CONTENT_ENCODED_RE = re.compile(
    r"<content:encoded><!\[CDATA\[(.*?)\]\]></content:encoded>", re.S
)

VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe", "ins", "embed", "button"})
SKIP_CLASSES = frozenset({"loading-indicator", "paywall", "pullquote", "author-about__list"})
BODY_INLINE_TAGS = frozenset({"em", "i", "strong", "b", "sup", "sub"})
BODY_BLOCK_TAGS = frozenset({"p", "h2", "h3", "h4", "blockquote", "ul", "ol", "li"})


# --- helpers ------------------------------------------------------------------
def xml_safe(text: str) -> str:
    return XML_ILLEGAL_RE.sub("", text)


def cdata(text: str) -> str:
    return xml_safe(text).replace("]]>", "]]]]><![CDATA[>")


def clean_text(text: str) -> str:
    stripped = INVISIBLE_RE.sub("", html.unescape(TAG_RE.sub(" ", text)))
    return WS_RE.sub(" ", stripped.replace("\xa0", " ")).strip()


def canonical_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith("/"):
        raw = urljoin(BASE, raw)
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https"):
        return ""
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(("https", parts.netloc.lower(), path, "", ""))


def first_str(val: object) -> str:
    if isinstance(val, list):
        return str(val[0]) if val else ""
    return str(val) if val is not None else ""


def parse_iso_dt(raw: str, rank: int = 0) -> dt.datetime:
    raw = (raw or "").strip()
    if raw:
        try:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(IST) - dt.timedelta(seconds=rank)
        except ValueError:
            pass
    return dt.datetime.now(IST) - dt.timedelta(seconds=rank)


def pick_srcset_url(srcset: str, fallback_src: str = "") -> str:
    """Pick the best non-data image URL from a responsive srcset attribute."""
    candidates: list[tuple[int, str]] = []
    for part in (srcset or "").split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0].strip()
        if not url or url.startswith("data:"):
            continue
        width = 0
        if len(tokens) > 1 and tokens[1].endswith("w"):
            try:
                width = int(tokens[1][:-1])
            except ValueError:
                width = 0
        candidates.append((width, urljoin(BASE, url)))

    if candidates:
        # Prefer the smallest candidate >= PREFERRED_IMG_WIDTH, else the widest.
        large = [c for c in candidates if c[0] >= PREFERRED_IMG_WIDTH]
        chosen = min(large, key=lambda c: c[0]) if large else max(candidates, key=lambda c: c[0])
        return chosen[1]

    fb = (fallback_src or "").strip()
    if fb and not fb.startswith("data:"):
        return urljoin(BASE, fb)
    return ""


def render_figure(src: str, alt: str = "", caption: str = "") -> str:
    if not src:
        return ""
    img = (
        f'<img src="{escape(src)}" alt="{escape(alt)}" '
        'style="max-width:100%;height:auto;" />'
    )
    cap = f"<figcaption>{escape(caption)}</figcaption>" if caption else ""
    return f"<figure>{img}{cap}</figure>"


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en"})
    return s


def fetch_text(session: requests.Session, url: str) -> str | None:
    last = ""
    for attempt in range(RETRIES + 1):
        try:
            r = session.get(url, timeout=(CONNECT_TIMEOUT, TIMEOUT))
            if r.status_code == HTTP_OK and r.text:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            last = f"HTTP {r.status_code}"
            if r.status_code == HTTP_NOT_FOUND:
                return None
        except requests.RequestException as e:  # pragma: no cover - network
            last = str(e)
        if attempt < RETRIES:
            time.sleep(1.5 * (attempt + 1))
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


def post_search(session: requests.Session, page: int) -> dict | None:
    payload = {
        "query": {"match_all": {}},
        "post_filter": {
            "bool": {
                "must": [
                    {"terms": {"search_api_language": ["en", "und"]}},
                    {"terms": {"fa_node_type_or_subtype": ["Response"]}},
                ],
                "must_not": [
                    {"terms": {"fa_node_type_or_subtype": ["Audio", "Issue"]}},
                ],
            }
        },
        "size": PER_PAGE,
        "from": page * PER_PAGE,
        "sort": [
            {"fa_normalized_date": {"order": "desc"}},
            {"title.sort": {"order": "desc"}},
        ],
        "track_total_hits": True,
    }
    last = ""
    for attempt in range(RETRIES + 1):
        try:
            r = session.post(
                SEARCH_API,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=(CONNECT_TIMEOUT, TIMEOUT),
            )
            if r.status_code == HTTP_OK:
                return r.json()
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:  # pragma: no cover - network
            last = str(e)
        if attempt < RETRIES:
            time.sleep(1.5 * (attempt + 1))
    if last:
        print(f"  search failed page={page}: {last}", file=sys.stderr)
    return None


# --- discovery ----------------------------------------------------------------
def parse_search_hits(data: dict, base_rank: int = 0) -> list[dict]:
    hits = ((data or {}).get("hits") or {}).get("hits") or []
    out: list[dict] = []
    for idx, hit in enumerate(hits):
        src = hit.get("_source") or {}
        url = canonical_url(first_str(src.get("fa_url")) or first_str(src.get("path")))
        title = clean_text(first_str(src.get("title")))
        if not url or not title:
            continue
        subtitle = clean_text(
            first_str(src.get("field_subtitle")) or first_str(src.get("fa_node_deck_copy"))
        )
        authors = clean_text(first_str(src.get("field_display_authors")))
        if not authors and isinstance(src.get("field_author__title"), list):
            authors = "; ".join(
                clean_text(str(a)) for a in src["field_author__title"] if clean_text(str(a))
            )
        image_url = first_str(
            src.get("fa_node_primary_image_url__issue_lg_1x")
            or src.get("fa_node_primary_image_url__desktop_1x")
            or src.get("fa_node_primary_image_url")
        ).strip()
        pub_dt = parse_iso_dt(first_str(src.get("fa_normalized_date")), base_rank + idx)
        out.append(
            {
                "url": url,
                "title": title,
                "subtitle": subtitle,
                "authors": authors,
                "image_url": urljoin(BASE, image_url) if image_url else "",
                "pub_dt": pub_dt,
            }
        )
    return out


def discover_candidates(session: requests.Session, existing: dict[str, str]) -> list[dict]:
    candidates: list[dict] = []
    seen: set[str] = set()
    stale_pages = 0

    for page in range(MAX_PAGES):
        data = post_search(session, page)
        if not data:
            break
        items = parse_search_hits(data, base_rank=page * PER_PAGE)
        if not items:
            break

        page_new = 0
        for item in items:
            if item["url"] in seen:
                continue
            seen.add(item["url"])
            candidates.append(item)
            if item["url"] not in existing:
                page_new += 1

        if existing and page_new == 0:
            stale_pages += 1
            if stale_pages >= 2:
                break
        else:
            stale_pages = 0

        if len(items) < PER_PAGE:
            break
        if DELAY > 0:
            time.sleep(DELAY)

    return candidates


# --- article HTML extraction --------------------------------------------------
class _ResponseArticleParser(HTMLParser):
    """Extract topper metadata, hero figure, and full response body."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[tuple[str, bool, str]] = []
        self.outer_dc_active = False

        # Topper metadata fallbacks
        self.title = ""
        self.subtitle = ""
        self.authors = ""
        self._meta_target = ""
        self._meta_buf: list[str] = []

        # Hero figure (outside outer_dc)
        self.hero_fig: dict[str, str] | None = None
        self._top_fig: dict[str, str] | None = None
        self._in_top_figcaption = False
        self._top_cap_buf: list[str] = []

        # Body state (inside outer_dc)
        self.body_parts: list[str] = []
        self._block_tag: str | None = None
        self._block_buf: list[str] = []
        self._in_list = 0
        self._body_fig: dict[str, str] | None = None
        self._in_body_figcaption = False
        self._body_cap_buf: list[str] = []
        self._bio_buf: list[str] = []
        self._in_bio = False
        self._resp_hdr_tag: str | None = None
        self._resp_hdr_buf: list[str] = []

    def _is_skipping(self) -> bool:
        return any(s for _, s, _ in self.stack)

    def _active_role(self, role: str) -> bool:
        return any(r == role for _, _, r in self.stack)

    def _flush_block(self) -> None:
        if not self._block_tag:
            return
        inner = "".join(self._block_buf).strip()
        if clean_text(inner) or "<img " in inner:
            self.body_parts.append(f"<{self._block_tag}>{inner}</{self._block_tag}>")
        self._block_tag = None
        self._block_buf = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        is_void = tag in VOID_TAGS

        skip = (
            self._is_skipping()
            or tag in SKIP_TAGS
            or bool(classes & SKIP_CLASSES)
        )

        role = ""
        if not skip:
            if not self.outer_dc_active and tag == "div" and "article-dropcap--inner" in classes:
                self.outer_dc_active = True
                role = "outer_dc"
            elif self.outer_dc_active:
                if tag == "div" and attr_map.get("id", "").startswith("response-"):
                    role = "response_hdr"
                elif tag == "div" and "author-about__description" in classes:
                    role = "author_bio"
                elif tag == "figure":
                    role = "body_fig"
            else:
                if tag == "figure":
                    role = "topper_fig"
                elif tag == "h1" and "topper__title" in classes:
                    self._meta_target = "title"
                    self._meta_buf = []
                elif tag == "h2" and "topper__subtitle" in classes:
                    self._meta_target = "subtitle"
                    self._meta_buf = []
                elif tag == "h3" and "topper__byline" in classes:
                    self._meta_target = "authors"
                    self._meta_buf = []

        if not is_void:
            self.stack.append((tag, skip, role))

        if role == "topper_fig":
            self._top_fig = {"src": "", "alt": "", "caption": "", "is_topper": ""}
        elif role == "body_fig":
            self._body_fig = {"src": "", "alt": "", "caption": ""}
        elif role == "author_bio":
            self._in_bio = True
            self._bio_buf = []

        if skip:
            return

        if not self.outer_dc_active:
            if self._top_fig is not None:
                if tag == "img":
                    src = pick_srcset_url(attr_map.get("srcset", ""), attr_map.get("src", ""))
                    if src:
                        self._top_fig["src"] = src
                        self._top_fig["alt"] = clean_text(attr_map.get("alt", ""))
                    if "topper__image" in classes:
                        self._top_fig["is_topper"] = "1"
                elif tag == "figcaption":
                    self._in_top_figcaption = True
                    self._top_cap_buf = []
            return

        # Inside outer .article-dropcap--inner
        if self._body_fig is not None:
            if tag == "img":
                src = pick_srcset_url(attr_map.get("srcset", ""), attr_map.get("src", ""))
                if src:
                    self._body_fig["src"] = src
                    self._body_fig["alt"] = clean_text(attr_map.get("alt", ""))
            elif tag == "figcaption":
                self._in_body_figcaption = True
                self._body_cap_buf = []
            return

        if self._active_role("response_hdr"):
            if tag in ("h3", "h4"):
                self._resp_hdr_tag = tag
                self._resp_hdr_buf = []
            return

        if self._in_bio:
            if tag == "br":
                self._bio_buf.append(" ")
            return

        if tag in ("ul", "ol"):
            self._flush_block()
            self._in_list += 1
            self.body_parts.append(f"<{tag}>")
        elif tag == "li" and self._in_list > 0:
            self.body_parts.append("<li>")
        elif tag == "blockquote" and self._in_list == 0:
            self._flush_block()
            self.body_parts.append("<blockquote>")
        elif tag in ("p", "h2", "h3", "h4") and self._in_list == 0:
            self._flush_block()
            self._block_tag = tag
            self._block_buf = []
        elif tag == "br":
            if self._block_tag:
                self._block_buf.append("<br />")
            elif self._in_list > 0:
                self.body_parts.append("<br />")
        elif tag == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith("#") and not href.lower().startswith("javascript:"):
                resolved = urljoin(BASE, href)
                frag = f'<a href="{escape(resolved)}">'
            else:
                frag = ""
            if frag:
                if self._block_tag:
                    self._block_buf.append(frag)
                elif self._in_list > 0:
                    self.body_parts.append(frag)
        elif tag in BODY_INLINE_TAGS:
            frag = f"<{tag}>"
            if self._block_tag:
                self._block_buf.append(frag)
            elif self._in_list > 0:
                self.body_parts.append(frag)

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS:
            return
        if not self.stack:
            return

        # Pop until matching tag to tolerate unclosed tags gracefully.
        popped_role = ""
        was_skip = False
        while self.stack:
            top_tag, top_skip, top_role = self.stack.pop()
            if top_tag == tag:
                popped_role = top_role
                was_skip = top_skip
                break

        if not self.outer_dc_active:
            if self._meta_target and tag in ("h1", "h2", "h3"):
                val = clean_text("".join(self._meta_buf))
                if self._meta_target == "title" and not self.title:
                    self.title = val
                elif self._meta_target == "subtitle" and not self.subtitle:
                    self.subtitle = val
                elif self._meta_target == "authors" and not self.authors:
                    self.authors = val
                self._meta_target = ""
                self._meta_buf = []
            if self._in_top_figcaption and tag == "figcaption" and self._top_fig is not None:
                self._top_fig["caption"] = clean_text("".join(self._top_cap_buf))
                self._in_top_figcaption = False
            if popped_role == "topper_fig" and self._top_fig is not None:
                if self._top_fig["is_topper"] and self._top_fig["src"] and self.hero_fig is None:
                    self.hero_fig = self._top_fig
                self._top_fig = None
            return

        if popped_role == "outer_dc":
            self._flush_block()
            self.outer_dc_active = False
            return

        if was_skip:
            return

        if self._in_body_figcaption and tag == "figcaption" and self._body_fig is not None:
            self._body_fig["caption"] = clean_text("".join(self._body_cap_buf))
            self._in_body_figcaption = False
            return

        if popped_role == "body_fig" and self._body_fig is not None:
            fig_html = render_figure(
                self._body_fig["src"],
                self._body_fig["alt"],
                self._body_fig["caption"],
            )
            if fig_html:
                self.body_parts.append(fig_html)
            self._body_fig = None
            return

        if popped_role == "author_bio":
            bio = clean_text("".join(self._bio_buf))
            if bio:
                self.body_parts.append(f"<p><em>{escape(bio)}</em></p>")
            self._in_bio = False
            self._bio_buf = []
            return

        if self._resp_hdr_tag and tag == self._resp_hdr_tag:
            text = clean_text("".join(self._resp_hdr_buf))
            if text:
                if self._resp_hdr_tag == "h3":
                    self.body_parts.append(f"<h3>{escape(text)}</h3>")
                else:
                    self.body_parts.append(f"<p><strong>{escape(text)}</strong></p>")
            self._resp_hdr_tag = None
            self._resp_hdr_buf = []
            return

        if tag in ("ul", "ol") and self._in_list > 0:
            self._in_list -= 1
            self.body_parts.append(f"</{tag}>")
        elif tag == "li" and self._in_list > 0:
            self.body_parts.append("</li>")
        elif tag == "blockquote" and self._in_list == 0:
            self._flush_block()
            self.body_parts.append("</blockquote>")
        elif tag == self._block_tag:
            self._flush_block()
        elif tag == "a":
            if self._block_tag and self._block_buf and any(b.startswith("<a ") for b in self._block_buf):
                self._block_buf.append("</a>")
            elif self._in_list > 0:
                self.body_parts.append("</a>")
        elif tag in BODY_INLINE_TAGS:
            if self._block_tag:
                self._block_buf.append(f"</{tag}>")
            elif self._in_list > 0:
                self.body_parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        cleaned = INVISIBLE_RE.sub("", data)
        if self._is_skipping():
            return
        if not self.outer_dc_active:
            if self._meta_target:
                self._meta_buf.append(cleaned)
            elif self._in_top_figcaption:
                self._top_cap_buf.append(cleaned)
            return

        if self._in_body_figcaption:
            self._body_cap_buf.append(cleaned)
        elif self._resp_hdr_tag:
            self._resp_hdr_buf.append(cleaned)
        elif self._in_bio:
            self._bio_buf.append(cleaned)
        elif self._block_tag:
            self._block_buf.append(escape(cleaned))
        elif self._in_list > 0:
            self.body_parts.append(escape(cleaned))

    def handle_entityref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self.handle_data(html.unescape(f"&#{name};"))


def parse_article_html(raw_html: str, meta: dict) -> tuple[str, str, str]:
    """Return (body_html, subtitle, authors) from a Foreign Affairs article page."""
    parser = _ResponseArticleParser()
    parser.feed(raw_html)
    parser.close()

    subtitle = meta.get("subtitle") or parser.subtitle
    authors = meta.get("authors") or parser.authors

    parts: list[str] = []
    if authors:
        parts.append(f"<p><strong>By {escape(authors)}</strong></p>")
    if subtitle and subtitle.lower() != meta.get("title", "").lower():
        parts.append(f"<p><em>{escape(subtitle)}</em></p>")

    if parser.hero_fig and parser.hero_fig.get("src"):
        parts.append(
            render_figure(
                parser.hero_fig["src"],
                parser.hero_fig.get("alt", ""),
                parser.hero_fig.get("caption", ""),
            )
        )
    elif meta.get("image_url"):
        parts.append(render_figure(meta["image_url"], meta.get("title", "")))

    parts.extend(parser.body_parts)
    body_html = "\n".join(p for p in parts if p)
    return body_html, subtitle, authors


# --- RSS rendering & persistence ----------------------------------------------
def render_item(meta: dict, body_html: str, pub_override: dt.datetime | None = None) -> str:
    url = meta["url"]
    title = meta["title"]
    subtitle = meta.get("subtitle") or ""
    authors = meta.get("authors") or ""
    pub_dt = pub_override or meta["pub_dt"]

    desc = subtitle or clean_text(body_html)[:400] or title
    creator = f"      <dc:creator>{escape(xml_safe(authors))}</dc:creator>\n" if authors else ""

    return (
        "    <item>\n"
        f"      <title>{escape(xml_safe(title))}</title>\n"
        f"      <link>{escape(url)}</link>\n"
        f'      <guid isPermaLink="true">{escape(url)}</guid>\n'
        f"      <pubDate>{format_datetime(pub_dt)}</pubDate>\n"
        f"{creator}"
        f"      <description><![CDATA[{cdata(desc)}]]></description>\n"
        f"      <content:encoded><![CDATA[{cdata(body_html)}]]></content:encoded>\n"
        "    </item>"
    )


def _block_key(block: str) -> str:
    m = GUID_RE.search(block) or FEEDLINK_RE.search(block)
    return canonical_url(m.group(1)) if m else ""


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
    """True if stored item lacks full-text paragraphs."""
    m = CONTENT_ENCODED_RE.search(item_block or "")
    if not m:
        return True
    body = m.group(1)
    return len(re.findall(r"<p\b", body, re.I)) < MIN_BODY_PARAS + 1


def load_published(session: requests.Session, key: str) -> dict[str, str]:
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


def run_feed(session: requests.Session) -> int:
    key = FEED["key"]
    existing = load_published(session, key)
    candidates = discover_candidates(session, existing)
    print(f"[{key}] ({len(candidates)} candidates)")

    if not candidates:
        if existing:
            xml, kept = build_feed(FEED, existing)
            write_feed(FEED, xml, kept)
            print(f"  {key}: no candidates discovered, kept {kept} published items")
            return 0
        print(f"  {key}: no items discovered and no published history", file=sys.stderr)
        return 1

    newest_existing = sorted(
        existing, key=lambda k: (_block_date(existing[k]), k), reverse=True
    )[:REPAIR_WINDOW]
    repair_targets = {k for k in newest_existing if needs_repair(existing[k])}

    added = repaired = fetched = 0
    for item in candidates:
        link = item["url"]
        is_new = link not in existing
        is_repair = (not is_new) and (link in repair_targets)
        if not is_new and not is_repair:
            continue
        if fetched >= MAX_FETCH:
            continue
        if DELAY > 0 and fetched > 0:
            time.sleep(DELAY)

        page_html = fetch_text(session, link)
        if not page_html:
            continue
        body_html, subtitle, authors = parse_article_html(page_html, item)
        if len(re.findall(r"<p\b", body_html, re.I)) < MIN_BODY_PARAS:
            print(f"  skip empty body: {link}", file=sys.stderr)
            continue

        item_meta = {**item, "subtitle": subtitle, "authors": authors}
        if is_new:
            existing[link] = render_item(item_meta, body_html).strip()
            added += 1
        else:
            existing[link] = render_item(
                item_meta, body_html, pub_override=_block_date(existing[link])
            ).strip()
            repaired += 1
        fetched += 1

    if not existing:
        print(f"  {key}: failed to build any items", file=sys.stderr)
        return 1

    xml, kept = build_feed(FEED, existing)
    write_feed(FEED, xml, kept)
    print(f"  {key}: +{added} new, repaired {repaired}, feed now {kept}")
    return 0


def main() -> int:
    session = make_session()
    return run_feed(session)


if __name__ == "__main__":
    raise SystemExit(main())
