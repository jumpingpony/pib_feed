#!/usr/bin/env python3
"""Build an RSS feed of UPSC's "What's New" notices (www.upsc.gov.in).

UPSC's official /rss-feed/ endpoint (successor to /rss.php) covers only
recruitment advertisements, duplicates items with empty titles/links, and emits
epoch pubDates.

The live What's New stream is embedded directly in the Next.js App Router RSC
payload on https://www.upsc.gov.in/home/ under ``latestUpdates``, filtered to
entries whose ``category`` list includes ``"whats-new"``. Most entries carry
real IST timestamps and direct English/Hindi PDF URLs under /uploads/;
examination notifications link to /latest-updates/examinations/<id>, which
carries the notification PDFs and apply-online link in its own RSC payload.

Output: public/upsc-whats-new/feed.xml + index.html, merged with the
already-published feed (UPSC_PUBLISHED_BASE_URL) so older notices persist
beyond the homepage window.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import urljoin, urlsplit
from xml.sax.saxutils import escape, quoteattr

import requests

BASE = "https://www.upsc.gov.in"
LISTING = BASE + "/home/"
UA = os.environ.get(
    "UPSC_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36",
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
HTTP_OK = 200

# --- tunables -----------------------------------------------------------------
TIMEOUT = int(os.environ.get("UPSC_TIMEOUT", "60"))
RETRIES = int(os.environ.get("UPSC_RETRIES", "2"))
OUT_DIR = os.environ.get("UPSC_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("UPSC_PUBLISHED_BASE_URL", "").strip().rstrip("/")
MAX_FETCH = int(os.environ.get("UPSC_MAX_FETCH", "40"))

FEED = {
    "key": "upsc-whats-new",
    "title": "What's New - UPSC (unofficial)",
    "desc": (
        "Unofficial feed of Union Public Service Commission What's New notices: "
        "examination notifications, results, time tables, e-summons, interview "
        "schedules, addenda and recruitment advertisements."
    ),
    "max_items": 400,
}

NEXT_F_RE = re.compile(r"<script[^>]*>self\.__next_f\.push\((\[.*?\])\)</script>", re.S)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
XML_ILLEGAL_RE = re.compile(r"[^\x09\x0a\x0d\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]")
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
GUID_TAG_RE = re.compile(r"<guid[^>]*>([^<]+)</guid>")
PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    """Create a requests session using the standard desktop User-Agent."""
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en"})
    return s


def fetch_text(session: requests.Session, url: str) -> str | None:
    """GET text with retries; return None on HTTP failure or exception."""
    last = None
    for _ in range(RETRIES + 1):
        try:
            r = session.get(url, timeout=TIMEOUT)
            if r.status_code == HTTP_OK and r.text:
                return r.text
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:  # pragma: no cover - network
            last = str(e)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


# --- text & RSC helpers -------------------------------------------------------
def clean_text(text: str) -> str:
    """Strip markup, unescape HTML entities, and normalize whitespace."""
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", text or ""))).strip()


def _clean_opt(val: object) -> str | None:
    """Return stripped text unless absent or Next.js RSC's '$undefined' sentinel."""
    if not isinstance(val, str):
        return None
    s = clean_text(val)
    if not s or s == "$undefined":
        return None
    return s


def xml_safe(text: str) -> str:
    """Strip control characters disallowed in XML 1.0."""
    return XML_ILLEGAL_RE.sub("", text)


def cdata(text: str) -> str:
    """Make HTML safe to embed inside a CDATA section."""
    return xml_safe(text).replace("]]>", "]]]]><![CDATA[>")


def abs_url(raw: str) -> str:
    """Resolve relative site paths against BASE."""
    return urljoin(BASE + "/", raw.strip())


def format_size(byte_count: object) -> str:
    """Format byte counts into KB/MB strings for document links."""
    if not isinstance(byte_count, (int, float)) or byte_count <= 0:
        return ""
    if byte_count < 1024:
        return f"{int(byte_count)} B"
    if byte_count < 1024 * 1024:
        return f"{byte_count / 1024:.1f} KB"
    return f"{byte_count / (1024 * 1024):.2f} MB"


def extract_rsc_text(page_html: str) -> str:
    """Decode and join Next.js App Router ``self.__next_f.push`` string chunks."""
    chunks: list[str] = []
    for match in NEXT_F_RE.finditer(page_html):
        try:
            payload = json.loads(match.group(1))
        except ValueError:
            continue
        if len(payload) >= 2 and isinstance(payload[1], str):
            chunks.append(payload[1])
    return "".join(chunks) if chunks else page_html


def _decode_json_after(text: str, marker: str):
    """Decode the JSON object/array immediately following ``marker``."""
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        pos = text.find(marker, idx)
        if pos == -1:
            return None
        start = pos + len(marker)
        while start < len(text) and text[start].isspace():
            start += 1
        try:
            value, _ = decoder.raw_decode(text, start)
            return value
        except ValueError:
            idx = pos + len(marker)


def parse_date(raw: object) -> dt.datetime:
    """Parse UPSC's naive IST timestamps (or aware ISO timestamps) into IST."""
    if isinstance(raw, str):
        text = raw.strip()
        if text and text != "$undefined":
            try:
                parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    return parsed.replace(tzinfo=IST)
                return parsed.astimezone(IST)
            except ValueError:
                pass
    return dt.datetime.now(IST).replace(microsecond=0)


# --- source parsing -----------------------------------------------------------
def parse_whats_new(page_html: str) -> list[dict]:
    """Extract normalized entries from the homepage 'What's New' tab."""
    rsc = extract_rsc_text(page_html)
    updates = _decode_json_after(rsc, '"latestUpdates":')
    if not isinstance(updates, list):
        return []

    out: list[dict] = []
    seen_guids: set[str] = set()
    for raw in updates:
        if not isinstance(raw, dict):
            continue
        cats = raw.get("category") or []
        if "whats-new" not in cats:
            continue
        title = _clean_opt(raw.get("title"))
        if not title:
            continue
        raw_link = _clean_opt(raw.get("link"))
        raw_hi = _clean_opt(raw.get("linkHindi"))
        link = abs_url(raw_link) if raw_link else ""
        link_hi = abs_url(raw_hi) if raw_hi else ""
        entry_id = _clean_opt(raw.get("id"))
        guid = entry_id or f"{link or LISTING}#{title}"
        if guid in seen_guids:
            continue
        seen_guids.add(guid)
        out.append(
            {
                "guid": guid,
                "title": title,
                "date": parse_date(raw.get("date")),
                "description": _clean_opt(raw.get("description")) or "",
                "link": link,
                "link_hindi": link_hi,
                "is_pinned": bool(raw.get("isPinned")),
            }
        )
    return out


def parse_exam_detail(page_html: str) -> dict | None:
    """Extract document metadata and PDF links from an exam detail RSC page."""
    rsc = extract_rsc_text(page_html)
    group = _decode_json_after(rsc, '"group":')
    if not isinstance(group, dict):
        return None
    docs: list[dict] = []
    for doc in group.get("documents") or []:
        if not isinstance(doc, dict):
            continue
        pdf = _clean_opt(doc.get("fileUrl"))
        pdf_hi = _clean_opt(doc.get("fileUrlHindi"))
        docs.append(
            {
                "title": _clean_opt(doc.get("title")) or "Document",
                "pdf": abs_url(pdf) if pdf else "",
                "pdf_hindi": abs_url(pdf_hi) if pdf_hi else "",
                "size": format_size(doc.get("fileSize")),
                "size_hindi": format_size(doc.get("fileSizeHindi")),
                "apply_online": _clean_opt(doc.get("applyOnline")) or "",
            }
        )
    return {
        "post_title": _clean_opt(group.get("postTitle")) or "",
        "doc_type": _clean_opt(group.get("documentType")) or "",
        "docs": docs,
    }


def is_detail_page(url: str) -> bool:
    """True when URL points to an on-site UPSC notice page rather than a PDF."""
    if not url:
        return False
    parts = urlsplit(url)
    base_host = urlsplit(BASE).netloc
    if parts.netloc != base_host:
        return False
    if parts.path.lower().endswith(".pdf"):
        return False
    return parts.path.rstrip("/") != "/home"


def notice_category(item: dict) -> str:
    """Derive a concise RSS category from an item's detail type or title prefix."""
    detail = item.get("detail") or {}
    if detail.get("doc_type"):
        return detail["doc_type"]
    if ":" in item["title"]:
        prefix = item["title"].split(":", 1)[0].strip()
        if 2 <= len(prefix) <= 45:
            return prefix
    return "What's New"


def primary_pdf(item: dict) -> str:
    """Best English PDF URL for enclosure, or empty string if text-only."""
    link = item.get("link") or ""
    if link.lower().endswith(".pdf"):
        return link
    detail = item.get("detail") or {}
    for doc in detail.get("docs") or []:
        if doc.get("pdf"):
            return doc["pdf"]
    return ""


# --- rendering & merging ------------------------------------------------------
def _doc_links_html(item: dict) -> list[str]:
    """Build list items for all English/Hindi PDFs and online application links."""
    links: list[str] = []
    detail = item.get("detail")
    if detail and detail.get("docs"):
        for doc in detail["docs"]:
            label = escape(doc["title"])
            if doc["pdf"]:
                sz = f" ({escape(doc['size'])})" if doc["size"] else ""
                links.append(f'<li><a href="{escape(doc["pdf"])}">{label} - English PDF{sz}</a></li>')
            if doc["pdf_hindi"]:
                sz = f" ({escape(doc['size_hindi'])})" if doc["size_hindi"] else ""
                links.append(f'<li><a href="{escape(doc["pdf_hindi"])}">{label} - Hindi PDF{sz}</a></li>')
            if doc["apply_online"]:
                links.append(f'<li><a href="{escape(doc["apply_online"])}">Apply Online</a></li>')
        return links

    if item.get("link"):
        label = "Download PDF" if item["link"].lower().endswith(".pdf") else "Open Notice"
        links.append(f'<li><a href="{escape(item["link"])}">{label}</a></li>')
    if item.get("link_hindi"):
        links.append(f'<li><a href="{escape(item["link_hindi"])}">Download PDF (Hindi)</a></li>')
    return links


def render_body(item: dict) -> str:
    """Render an HTML document card for ``<content:encoded>``."""
    parts = [f"<p><strong>{escape(xml_safe(item['title']))}</strong></p>"]
    if item.get("description"):
        parts.append(f"<p>{escape(xml_safe(item['description']))}</p>")

    detail = item.get("detail") or {}
    meta = [f"<li>Section: What's New</li>"]
    if detail.get("post_title"):
        meta.append(f"<li>Exam/Post: {escape(xml_safe(detail['post_title']))}</li>")
    if detail.get("doc_type"):
        meta.append(f"<li>Document: {escape(xml_safe(detail['doc_type']))}</li>")
    meta.append(f"<li>Published: {item['date']:%d %B %Y, %H:%M IST}</li>")
    parts.append(f"<ul>{''.join(meta)}</ul>")

    doc_links = _doc_links_html(item)
    if doc_links:
        parts.append(f"<ul>{''.join(doc_links)}</ul>")

    page_url = item["link"] if is_detail_page(item.get("link") or "") else LISTING
    page_label = "Notice page on upsc.gov.in" if page_url != LISTING else "What's New on upsc.gov.in"
    parts.append(f'<p><a href="{escape(page_url)}">{page_label}</a></p>')
    return "\n".join(parts)


def render_item(item: dict) -> str:
    """Render one RSS 2.0 ``<item>`` block."""
    title = xml_safe(item["title"])
    summary = xml_safe(
        f"{item['title']} — {item['description']}" if item.get("description") else item["title"]
    )
    link = item.get("link") or primary_pdf(item) or LISTING
    pdf = primary_pdf(item)
    enclosure = f'      <enclosure url={quoteattr(pdf)} type="application/pdf" />\n' if pdf else ""
    cat = xml_safe(notice_category(item))
    body = render_body(item)
    return (
        "    <item>\n"
        f"      <title>{escape(title)}</title>\n"
        f"      <link>{escape(link)}</link>\n"
        f'      <guid isPermaLink="false">{escape(xml_safe(item["guid"]))}</guid>\n'
        f"      <pubDate>{format_datetime(item['date'])}</pubDate>\n"
        f"      <category>{escape(cat)}</category>\n"
        f"{enclosure}"
        f"      <description>{escape(summary)}</description>\n"
        f"      <content:encoded><![CDATA[{cdata(body)}]]></content:encoded>\n"
        "    </item>"
    )


def load_published(session: requests.Session, key: str) -> dict[str, tuple[str, dt.datetime]]:
    """Load already-published item blocks so history survives past the 46-row window."""
    if not PUBLISHED_BASE_URL:
        return {}
    body = fetch_text(session, f"{PUBLISHED_BASE_URL}/{key}/feed.xml")
    if not body:
        return {}
    items: dict[str, tuple[str, dt.datetime]] = {}
    for m in ITEM_RE.finditer(body):
        block = m.group(0).strip()
        g = GUID_TAG_RE.search(block)
        if not g:
            continue
        guid = html.unescape(g.group(1).strip())
        d = PUBDATE_RE.search(block)
        try:
            when = parsedate_to_datetime(d.group(1)) if d else dt.datetime(1970, 1, 1, tzinfo=IST)
        except (TypeError, ValueError):
            when = dt.datetime(1970, 1, 1, tzinfo=IST)
        items[guid] = (block, when)
    print(f"  {key}: loaded {len(items)} published items")
    return items


def build_feed(merged: dict[str, tuple[str, dt.datetime]]) -> tuple[str, int]:
    """Assemble RSS 2.0 channel XML, ordered newest-first."""
    ordered = sorted(merged.items(), key=lambda kv: (kv[1][1], kv[0]), reverse=True)
    blocks = [block for _, (block, _) in ordered][: FEED["max_items"]]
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
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{escape(FEED['title'])}</title>\n"
        f"    <link>{escape(LISTING)}</link>\n"
        f"    <description>{escape(FEED['desc'])}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{atom}"
        + "\n".join(blocks)
        + "\n  </channel>\n</rss>\n"
    )
    return xml, len(blocks)


def write_feed(xml: str, count: int) -> None:
    """Write feed.xml and landing index.html under OUT_DIR/<key>/."""
    d = os.path.join(OUT_DIR, FEED["key"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(xml)
    with open(os.path.join(d, "index.html"), "w", encoding="utf-8") as f:
        f.write(
            "<!doctype html><meta charset='utf-8'>"
            f"<title>{escape(FEED['title'])}</title>"
            f"<h1>{escape(FEED['title'])}</h1>"
            f"<p>{escape(FEED['desc'])}</p>"
            "<p>Subscribe: <a href='feed.xml'>feed.xml</a></p>"
            f"<p>{count} items. Rebuilt automatically.</p>"
        )


def collect(session: requests.Session, existing_guids: set[str]) -> list[dict] | None:
    """Fetch /home/, filter What's New entries, and enrich new detail pages."""
    page = fetch_text(session, LISTING)
    if not page:
        return None
    items = parse_whats_new(page)
    if not items:
        print(f"  {FEED['key']}: parsed 0 whats-new items from {LISTING}", file=sys.stderr)
        return None

    fetched = 0
    for item in items:
        if item["guid"] in existing_guids:
            continue
        if not is_detail_page(item["link"]):
            continue
        if fetched >= MAX_FETCH:
            break
        fetched += 1
        detail_html = fetch_text(session, item["link"])
        if detail_html:
            item["detail"] = parse_exam_detail(detail_html)
    return items


def main() -> int:
    """Build and write the UPSC What's New RSS feed."""
    session = make_session()
    merged = load_published(session, FEED["key"])
    items = collect(session, set(merged))
    if items is None:
        return 1

    new = 0
    for item in items:
        if item["guid"] in merged:
            continue
        new += 1
        merged[item["guid"]] = (render_item(item).strip(), item["date"])

    xml, kept = build_feed(merged)
    write_feed(xml, kept)
    print(f"  {FEED['key']}: {len(items)} scanned, +{new} new, feed now {kept}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
