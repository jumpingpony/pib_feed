#!/usr/bin/env python3
"""Build RSS feed from the Office of the Principal Scientific Adviser (psa.gov.in).

psa.gov.in is a Next.js frontend backed by a Drupal CMS. The `/publications`
page embeds the full publications catalog inside `<script id="__NEXT_DATA__">`
under `props.pageProps.pageData.publications.publications` (title, canonical
page URL, publication date, cover image URL, and direct PDF URL).

Steady state is polite: only the single `/publications` listing page is fetched.

Output: public/psa-publications/feed.xml + public/psa-publications/index.html,
merging the previously-published copy so history survives a transient scrape
failure. An unreachable listing only warns and keeps the merged feed; a listing
that parses to no items exits non-zero so a markup or schema change is caught.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import sys
import time
from email.utils import format_datetime, parsedate_to_datetime
from urllib.parse import urljoin
from xml.sax.saxutils import escape

import requests

BASE = "https://www.psa.gov.in"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36"
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# --- global tunables ----------------------------------------------------------
TIMEOUT = float(os.environ.get("PSA_TIMEOUT", "30"))
CONNECT_TIMEOUT = float(os.environ.get("PSA_CONNECT_TIMEOUT", "15"))
RETRIES = int(os.environ.get("PSA_RETRIES", "1"))
OUT_DIR = os.environ.get("PSA_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("PSA_PUBLISHED_BASE_URL", "").strip().rstrip("/")
MAX_ITEMS = int(os.environ.get("PSA_MAX_ITEMS", "400"))

FEEDS = {
    "psa-publications": {
        "title": "Publications & Reports - PSA",
        "desc": (
            "Unofficial feed of Publications & Reports from the Office of the "
            "Principal Scientific Adviser to the Government of India."
        ),
        "page": f"{BASE}/publications",
        "max_items": MAX_ITEMS,
    },
}


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en"})
    return s


def fetch(session: requests.Session, url: str) -> str | None:
    last = None
    for attempt in range(RETRIES + 1):
        try:
            r = session.get(url, timeout=(CONNECT_TIMEOUT, TIMEOUT))
            if r.status_code == 200 and r.text:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            last = f"HTTP {r.status_code}"
            if r.status_code == 404:
                return None
        except requests.RequestException as e:  # pragma: no cover - network
            last = str(e)
        if attempt < RETRIES:
            time.sleep(2.0)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


# --- xml safety ---------------------------------------------------------------
XML_ILLEGAL_RE = re.compile(
    "[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)


def xml_safe(text: str) -> str:
    return XML_ILLEGAL_RE.sub("", text)


def cdata(text: str) -> str:
    return xml_safe(text).replace("]]>", "]]]]><![CDATA[>")


# --- scraping -----------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
NEXT_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.S,
)


def clean(text: str) -> str:
    return html.unescape(TAG_RE.sub(" ", text)).replace("\xa0", " ").strip()


def parse_created_date(raw: str, rank: int, now: dt.datetime) -> dt.datetime:
    """Parse 'Dec 08 2026' into an IST datetime, preserving listing order via rank."""
    if raw:
        try:
            parsed = dt.datetime.strptime(raw.strip(), "%b %d %Y")
            when = dt.datetime(parsed.year, parsed.month, parsed.day, 12, tzinfo=IST)
            return min(when, now) - dt.timedelta(seconds=rank)
        except ValueError:
            pass
    return now - dt.timedelta(seconds=rank)


def parse_publications(page: str) -> list[dict]:
    """Parse /publications __NEXT_DATA__ JSON into normalized publication dicts."""
    m = NEXT_DATA_RE.search(page)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
        pubs = data["props"]["pageProps"]["pageData"]["publications"]["publications"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return []
    if not isinstance(pubs, list):
        return []

    out: list[dict] = []
    seen: set[str] = set()
    for entry in pubs:
        if not isinstance(entry, dict):
            continue
        title = clean(str(entry.get("title") or ""))
        raw_url = str(entry.get("url") or "").strip()
        raw_pdf = str(entry.get("pdfFile") or "").strip()
        link = urljoin(BASE, raw_url) if raw_url else (urljoin(BASE, raw_pdf) if raw_pdf else "")
        if not title or not link or link in seen:
            continue
        seen.add(link)

        pdf_url = urljoin(BASE, raw_pdf) if raw_pdf else ""
        img = entry.get("image")
        image_url = ""
        image_alt = title
        if isinstance(img, dict) and img.get("url"):
            image_url = urljoin(BASE, str(img["url"]).strip())
            if img.get("alt"):
                image_alt = clean(str(img["alt"])) or title

        out.append(
            {
                "link": link,
                "title": title,
                "created": str(entry.get("created") or "").strip(),
                "pdf_url": pdf_url,
                "image_url": image_url,
                "image_alt": image_alt,
            }
        )
    return out


# --- feed I/O -----------------------------------------------------------------
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
FEEDLINK_RE = re.compile(r"<link>([^<]+)</link>")
PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")


def _block_link(block: str) -> str | None:
    m = FEEDLINK_RE.search(block)
    return html.unescape(m.group(1)).strip() if m else None


def _block_date(block: str) -> dt.datetime:
    m = PUBDATE_RE.search(block)
    if m:
        try:
            return parsedate_to_datetime(m.group(1).strip())
        except (TypeError, ValueError):
            pass
    return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def load_published(session: requests.Session, key: str) -> dict[str, tuple[dt.datetime, str]]:
    if not PUBLISHED_BASE_URL:
        return {}
    body = fetch(session, f"{PUBLISHED_BASE_URL}/{key}/feed.xml")
    if not body:
        return {}
    items: dict[str, tuple[dt.datetime, str]] = {}
    for m in ITEM_RE.finditer(body):
        block = m.group(0).strip()
        link = _block_link(block)
        if link:
            items[link] = (_block_date(block), block)
    print(f"  {key}: loaded {len(items)} published items")
    return items


def render_item(item: dict, when: dt.datetime) -> str:
    parts: list[str] = []
    if item["image_url"]:
        parts.append(
            f'<figure><img src="{escape(item["image_url"])}" '
            f'alt="{escape(item["image_alt"])}" '
            f'style="max-width:100%;height:auto;" /></figure>'
        )
    if item["created"]:
        parts.append(f"<p>Published: {escape(item['created'])}</p>")
    if item["pdf_url"]:
        parts.append(f'<p><a href="{escape(item["pdf_url"])}">Download publication (PDF)</a></p>')
    body = "\n".join(parts) if parts else f'<p><a href="{escape(item["link"])}">View publication</a></p>'

    summary = clean(body)
    if len(summary) > 500:
        summary = summary[:500].rsplit(" ", 1)[0] + "…"

    enclosure = (
        f'      <enclosure url="{escape(item["pdf_url"])}" type="application/pdf" />\n'
        if item["pdf_url"]
        else ""
    )
    return (
        "    <item>\n"
        f"      <title>{escape(xml_safe(item['title']))}</title>\n"
        f"      <link>{escape(item['link'])}</link>\n"
        f"      <guid isPermaLink=\"true\">{escape(item['link'])}</guid>\n"
        f"      <pubDate>{format_datetime(when)}</pubDate>\n"
        f"{enclosure}"
        f"      <description>{escape(xml_safe(summary))}</description>\n"
        f"      <content:encoded><![CDATA[{cdata(body)}]]></content:encoded>\n"
        "    </item>"
    )


def build_feed(key: str, items: dict[str, tuple[dt.datetime, str]]) -> tuple[str, int]:
    feed = FEEDS[key]
    ordered = sorted(items.values(), key=lambda t: t[0], reverse=True)[: feed["max_items"]]
    blocks = [b for _, b in ordered]
    now = format_datetime(dt.datetime.now(IST))
    self_url = f"{PUBLISHED_BASE_URL}/{key}/feed.xml" if PUBLISHED_BASE_URL else ""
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
        f"    <title>{escape(feed['title'])}</title>\n"
        f"    <link>{escape(feed['page'])}</link>\n"
        f"    <description>{escape(feed['desc'])}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{atom}"
        + "\n".join(blocks)
        + "\n  </channel>\n</rss>\n"
    )
    return xml, len(blocks)


def write_feed(key: str, xml: str, count: int) -> None:
    feed = FEEDS[key]
    d = os.path.join(OUT_DIR, key)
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


# --- per-feed builder ---------------------------------------------------------
def run_publications(session: requests.Session, now: dt.datetime) -> tuple[int, bool]:
    """Build the PSA publications feed; the flag says the listing still parses."""
    key = "psa-publications"
    print(f"[{key}]")
    merged = load_published(session, key)
    page = fetch(session, FEEDS[key]["page"])
    items = parse_publications(page) if page else []

    ok = True
    if not page:
        print(
            f"  {key}: listing unreachable after {RETRIES + 1} attempt(s); "
            "serving the merged copy",
            file=sys.stderr,
        )
    elif not items:
        ok = False
        print(f"  {key}: listing parsed 0 items; the markup or schema changed", file=sys.stderr)

    if not items and not merged:
        print(f"  {key}: no items and no published history; nothing written", file=sys.stderr)
        return 0, ok

    new = 0
    for rank, it in enumerate(items):
        if it["link"] in merged:
            continue
        when = parse_created_date(it["created"], rank, now)
        merged[it["link"]] = (when, render_item(it, when).strip())
        new += 1
    xml, kept = build_feed(key, merged)
    write_feed(key, xml, kept)
    print(f"  {key}: +{new} new, feed now {kept}")
    return kept, ok


# --- main ---------------------------------------------------------------------
def main() -> int:
    session = make_session()
    now = dt.datetime.now(IST)
    kept, ok = run_publications(session, now)
    print("Done:", {"psa-publications": kept})
    if not ok:
        print("incomplete: psa-publications", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
