#!/usr/bin/env python3
"""Build RSS feeds from MP-IDSA (idsa.in).

The Manohar Parrikar Institute for Defence Studies and Analyses publishes its
research — commentaries, issue briefs, occasional papers, monographs, books,
policy briefs, backgrounders and war analyses — on a WordPress site, but exposes
**no usable feed** for them: its `wp-json` REST API is blocked (HTTP 403), and
the built-in WordPress taxonomy feeds for the `publication-type` taxonomy return
empty (the publications are a custom post type excluded from the feed query).
The one real feed, `/feed`, is a stale sitewide mix.

Every publication listing is, however, plain server-rendered HTML at
`/publication-type/<slug>` (paginated `/page/N`), where each item is one
`<article class="author-of-the-post ...">` block carrying its link, title,
summary, authors and — unlike PRS — a real publication date. So feeds can be
reconstructed cleanly by scraping the listing pages.

Feeds built here (one per publication type):

  idsa-comments                /publication-type/comments
  idsa-issue-briefs            /publication-type/issuebrief
  idsa-monographs              /publication-type/monograph
  idsa-backgrounders           /publication-type/backgrounder

Dates: commentaries/briefs carry a full "Month DD, YYYY" date, used directly.
Monographs carry only a year; those are anchored mid-year
and offset by listing rank to preserve newest-first order (as with PRS). Once an
item is seen it keeps its date via history-merge, so ordering is stable.

Pagination is polite: each run walks pages newest-first and stops at the first
page whose every item is already published, so steady-state runs fetch ~1 page
while the initial crawl backfills up to each feed's cap.

Output: public/<key>/feed.xml + public/<key>/index.html, each merging its
previously-published copy so history survives a transient scrape failure.
"""
from __future__ import annotations

import datetime as dt
import html
import os
import re
import sys
import time
import urllib.parse
from email.utils import format_datetime, parsedate_to_datetime
from xml.sax.saxutils import escape

import requests

BASE = "https://idsa.in"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36"
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# --- global tunables ----------------------------------------------------------
TIMEOUT = int(os.environ.get("IDSA_TIMEOUT", "60"))
RETRIES = int(os.environ.get("IDSA_RETRIES", "2"))
# Hard ceiling on pages crawled per feed per run (the early-stop below normally
# stops far sooner once it reaches already-published items).
MAX_PAGES = int(os.environ.get("IDSA_MAX_PAGES", "60"))
OUT_DIR = os.environ.get("IDSA_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("IDSA_PUBLISHED_BASE_URL", "").strip().rstrip("/")
DIGEST_DELAY = float(os.environ.get("IDSA_DIGEST_DELAY", "0.2"))
ONLY_FEEDS = {k.strip() for k in os.environ.get("IDSA_FEEDS", "").split(",") if k.strip()}

# --- the feeds ----------------------------------------------------------------
FEEDS = [
    {
        "key": "idsa-comments",
        "title": "Comments - MP-IDSA",
        "desc": "Unofficial feed of MP-IDSA commentaries (IDSA Comments).",
        "slug": "comments",
        "max_items": 500,
    },
    {
        "key": "idsa-issue-briefs",
        "title": "Issue Briefs - MP-IDSA",
        "desc": "Unofficial feed of MP-IDSA Issue Briefs.",
        "slug": "issuebrief",
        "max_items": 500,
    },
    {
        "key": "idsa-monographs",
        "title": "Monographs - MP-IDSA",
        "desc": "Unofficial feed of MP-IDSA Monographs.",
        "slug": "monograph",
        "max_items": 300,
    },
    {
        "key": "idsa-backgrounders",
        "title": "Backgrounders - MP-IDSA",
        "desc": "Unofficial feed of MP-IDSA Backgrounders.",
        "slug": "backgrounder",
        "max_items": 300,
    },
    {
        "key": "idsa-news-digests",
        "title": "News Digests - MP-IDSA",
        "desc": "Unofficial consolidated feed of active MP-IDSA news digests and monitors.",
        "link": f"{BASE}/news-digests",
        "kind": "digests",
        "max_items": 100,
    },
]

# Active 2025-2026 digest pages under https://idsa.in/news-digests.
# Order east-asia-economic-monitor ahead of daily-media-updates because IDSA's
# Daily Media Updates 2026 accordion accidentally lists EAEM PDFs.
DIGESTS: list[tuple[str, str]] = [
    ("cyber-digest", "Cyber Digest"),
    ("korea-newsletter", "Korea Newsletter"),
    ("west-asia-digest", "West Asia Digest"),
    ("east-asia-economic-monitor", "East Asia Economic Monitor"),
    ("daily-media-updates", "Daily Media Updates"),
    ("east-asia-military-monitor", "East Asia Military Monitor"),
    ("eurasian-digest", "Eurasian Digest"),
    ("defence_newsletter", "Defence Newsletter"),
    ("iran-digest", "Iran Digest"),
    ("insight-southeast-asia", "Insight Southeast Asia"),
    ("china-science-and-technology-review", "China Science and Technology Review"),
    ("china-military-digest", "China Military Digest"),
    ("us-canada-newsletter", "US-Canada Newsletter"),
    ("japan-digest", "Japan Digest"),
    ("non-traditional-security-digest", "Non-Traditional Security Digest"),
    ("africa-digest", "Africa Digest"),
    ("terror-tracker", "Terror Tracker"),
    ("pakistan-news-digest", "Pakistan News Digest"),
    ("pok-news-digest", "PoK News Digest"),
    ("strategic-digest", "Strategic Digest"),
    ("sylloge-on-west-asia", "Sylloge on West Asia"),
    ("sylloge-on-china", "Sylloge on China"),
    ("jammu-and-kashmir-digest", "Jammu and Kashmir Digest"),
]


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en"})
    return s


def fetch(session: requests.Session, url: str) -> str | None:
    last = None
    for _ in range(RETRIES + 1):
        try:
            r = session.get(url, timeout=TIMEOUT)
            if r.status_code == 200 and r.text:
                r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            last = f"HTTP {r.status_code}"
            if r.status_code == 404:
                return None
        except requests.RequestException as e:  # pragma: no cover - network
            last = str(e)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


# --- xml safety ---------------------------------------------------------------
# Strip codepoints illegal in XML 1.0 (they break parsers even inside CDATA).
XML_ILLEGAL_RE = re.compile(
    "[^\x09\x0a\x0d\x20-퟿-�\U00010000-\U0010ffff]"
)


def xml_safe(text: str) -> str:
    return XML_ILLEGAL_RE.sub("", text)


def cdata(text: str) -> str:
    return xml_safe(text).replace("]]>", "]]]]><![CDATA[>")


# --- scraping -----------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
ARTICLE_RE = re.compile(r'<article class="author-of-the-post.*?</article>', re.S)
LINK_RE = re.compile(r"href='(https://idsa\.in/publisher/[^']+)'")
H3_RE = re.compile(r"<h3>(.*?)</h3>", re.S)
DATE_LI_RE = re.compile(r"<!-- Date / Year -->\s*<li>(.*?)</li>", re.S)
AUTHOR_RE = re.compile(r'href="https://idsa\.in/human-resource/[^"]+">([^<]+)</a>')
# The summary is the text between the title anchor's close and the meta list.
SUMMARY_RE = re.compile(r"</h3>\s*</a>(.*?)<ul\b", re.S)

MONTHS = {m: i for i, m in enumerate(
    ["", "January", "February", "March", "April", "May", "June",
     "July", "August", "September", "October", "November", "December"], 0)}
FULL_DATE_RE = re.compile(r"([A-Z][a-z]+)\s+(\d{1,2}),\s+(\d{4})")
MONTH_YEAR_RE = re.compile(r"([A-Z][a-z]+)\s+(\d{4})")
YEAR_RE = re.compile(r"\b(19|20)\d\d\b")


def clean(text: str) -> str:
    return html.unescape(TAG_RE.sub(" ", text)).replace("\xa0", " ").strip()


def _parse_date(text: str, rank: int) -> tuple[dt.datetime | None, bool]:
    """Return (datetime, precise). `precise` is True when a day-level date was
    found (used as-is); otherwise the caller applies rank-ordering."""
    m = FULL_DATE_RE.search(text)
    if m and m.group(1) in MONTHS:
        y, mo, d = int(m.group(3)), MONTHS[m.group(1)], int(m.group(2))
        try:
            return dt.datetime(y, mo, d, 12, tzinfo=IST), True
        except ValueError:
            pass
    m = MONTH_YEAR_RE.search(text)
    if m and m.group(1) in MONTHS:
        y, mo = int(m.group(2)), MONTHS[m.group(1)]
        return dt.datetime(y, mo, 1, 12, tzinfo=IST), False
    m = YEAR_RE.search(text)
    if m:
        return dt.datetime(int(m.group(0)), 7, 1, 12, tzinfo=IST), False
    return None, False


def parse_page(page: str) -> list[dict]:
    """Parse one listing page into items, in the site's newest-first order."""
    out: list[dict] = []
    seen: set[str] = set()
    for blk in ARTICLE_RE.findall(page):
        lm = LINK_RE.search(blk)
        hm = H3_RE.search(blk)
        if not lm or not hm:
            continue
        link = lm.group(1)
        if link in seen:
            continue
        seen.add(link)
        title = clean(hm.group(1))
        if len(title) < 4:
            continue
        authors = [clean(a) for a in AUTHOR_RE.findall(blk)]
        sm = SUMMARY_RE.search(blk)
        summary = clean(sm.group(1)) if sm else ""
        dm = DATE_LI_RE.search(blk)
        date_text = clean(dm.group(1)) if dm else ""
        out.append(
            {
                "link": link,
                "title": title,
                "authors": [a for a in authors if a],
                "summary": summary,
                "date_text": date_text,
            }
        )
    return out


def fetch_detail(session: requests.Session, it: dict) -> None:
    """Fetch article detail page to extract full body and direct publication PDF."""
    text = fetch(session, it["link"])
    if not text:
        return

    # Extract full body text
    bm = re.search(r'<div class="footnote">(.*?)</div>\s*</div>', text, re.S)
    if bm:
        it["detail_body"] = bm.group(1).strip()
    else:
        im = re.search(r'<div class="[^"]*inner-content-area[^"]*">(.*?)<footer', text, re.S)
        if im:
            it["detail_body"] = im.group(1).strip()

    # Extract direct publication PDF link
    dm = re.search(r'<div class="donwload--pdfNew"[^>]*>.*?<a\s+[^>]*?href="([^"]+\.pdf)"', text, re.S | re.I)
    if dm:
        it["pdf"] = dm.group(1).strip()
    else:
        ignored_pdfs = {"moa-2021-v1.pdf", "fellowship-rules-amended_2011_compressed.pdf"}
        for pdf_url in re.findall(r'href="([^"]+wp-content/uploads/[^"]+\.pdf)"', text, re.I):
            base_name = pdf_url.split("/")[-1].lower()
            if base_name not in ignored_pdfs:
                it["pdf"] = pdf_url.strip()
                break


def build_body(it: dict) -> str:
    if it.get("series"):
        return "\n".join(
            [
                f"<p><strong>Digest Series:</strong> {escape(it['series'])}</p>",
                f"<p><strong>Issue:</strong> {escape(it['issue_label'])}</p>",
                f'<p><a href="{escape(it["pdf"])}">Download issue (PDF)</a></p>',
                f'<p><a href="{escape(it["source_url"])}">All issues on MP-IDSA</a></p>',
            ]
        )

    parts: list[str] = []

    # Original publication date banner
    if it.get("when"):
        orig_date = it["when"].strftime("%Y-%m-%d")
        parts.append(f'<p class="feed-orig-date"><strong>Original Publication Date:</strong> {orig_date}</p>')

    if it.get("authors"):
        parts.append(f"<p><strong>Author(s):</strong> {escape(', '.join(it['authors']))}</p>")

    if it.get("pdf"):
        parts.append(f'<p><a href="{escape(it["pdf"])}">Download publication (PDF)</a></p>')

    if it.get("detail_body"):
        parts.append(it["detail_body"])
    elif it.get("summary"):
        parts.append(f"<p>{escape(it['summary'])}</p>")

    parts.append(f'<p><a href="{escape(it["link"])}">Read on MP-IDSA</a></p>')
    return "\n".join(parts)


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


def render_item(it: dict, when: dt.datetime) -> str:
    body = build_body(it)
    summary = clean(body)
    encl = (
        f'      <enclosure url="{escape(it["pdf"])}" type="application/pdf" />\n'
        if it.get("pdf")
        else ""
    )
    return (
        "    <item>\n"
        f"      <title>{escape(xml_safe(it['title']))}</title>\n"
        f"      <link>{escape(it['link'])}</link>\n"
        f"      <guid isPermaLink=\"true\">{escape(it['link'])}</guid>\n"
        f"      <pubDate>{format_datetime(when)}</pubDate>\n"
        f"      <description>{escape(xml_safe(summary))}</description>\n"
        f"{encl}"
        f"      <content:encoded><![CDATA[{cdata(body)}]]></content:encoded>\n"
        "    </item>"
    )


def build_feed(feed: dict, items: dict[str, tuple[dt.datetime, str]]) -> tuple[str, int]:
    ordered = sorted(items.values(), key=lambda t: t[0], reverse=True)[: feed["max_items"]]
    blocks = [b for _, b in ordered]
    list_url = feed.get("link") or f"{BASE}/publication-type/{feed['slug']}"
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
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{escape(feed['title'])}</title>\n"
        f"    <link>{escape(list_url)}</link>\n"
        f"    <description>{escape(feed['desc'])}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{atom}"
        + "\n".join(blocks)
        + "\n  </channel>\n</rss>\n"
    )
    return xml, len(blocks)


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


# --- main ---------------------------------------------------------------------
def run_feed(session: requests.Session, feed: dict, now: dt.datetime) -> int:
    print(f"[{feed['key']}]")
    merged = load_published(session, feed["key"])
    slug = feed["slug"]
    rank = 0
    new_count = 0
    for page_no in range(1, MAX_PAGES + 1):
        url = f"{BASE}/publication-type/{slug}"
        if page_no > 1:
            url += f"/page/{page_no}"
        page = fetch(session, url)
        if not page:
            break
        items = parse_page(page)
        if not items:
            break
        page_new = 0
        for it in items:
            if it["link"] in merged:
                continue
            when, precise = _parse_date(it["date_text"], rank)
            if when is None:
                when = now - dt.timedelta(seconds=rank)
            elif not precise:
                # year/month-only: keep strict listing order within the year
                when = min(when, now) - dt.timedelta(seconds=rank)
            it["when"] = when
            fetch_detail(session, it)
            merged[it["link"]] = (when, render_item(it, when).strip())
            page_new += 1
            new_count += 1
            rank += 1
        # Politeness / steady state: once a whole page is already published,
        # everything below it is older and known — stop crawling.
        if page_new == 0:
            break
        if len(merged) >= feed["max_items"] and page_no >= 2:
            break
    xml, kept = build_feed(feed, merged)
    write_feed(feed, xml, kept)
    print(f"  {feed['key']}: +{new_count} new, feed now {kept}")
    return kept


# --- news digests -------------------------------------------------------------
_IGNORED_DIGEST_PDFS = {"moa-2021-v1.pdf", "fellowship-rules-amended_2011_compressed.pdf"}
_DIGEST_MONTHS: dict[str, int] = {
    "january": 1, "jan": 1, "januray": 1,
    "february": 2, "feb": 2, "feburary": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9, "setpember": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11, "noveber": 11, "novemeber": 11,
    "december": 12, "dec": 12, "deceember": 12, "decemeber": 12,
}
_VOL_ISSUE_RE = re.compile(r"\b(?:Vol(?:ume)?|Issue|No)\.?\s*[-:]?\s*\d+\b", re.I)
_DMY_YEAR_RE = re.compile(
    r"(?<![A-Za-z0-9])(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+),?\s+((?:19|20)\d{2})\b"
)
_MDY_YEAR_RE = re.compile(
    r"\b([A-Za-z]+)\s+(?:\d{1,2}\s*[-–to]+\s*)?(\d{1,2})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{2})\b"
)
_MONTH_RANGE_YEAR_RE = re.compile(
    r"\b([A-Za-z]+)\s*[-–/&]\s*(?:[A-Za-z]+\s*[-–/&]\s*)*([A-Za-z]+),?\s+((?:19|20)\d{2})\b"
)
_MONTH_YEAR_CI_RE = re.compile(r"\b([A-Za-z]+),?\s+((?:19|20)\d{2})\b")
_INNER_AREA_RE = re.compile(r'<div class="[^"]*inner-content-area[^"]*">(.*?)<footer', re.S)
_ISSUES_HEADING_RE = re.compile(r'<h2[^>]*class="[^"]*heading-bar[^"]*"[^>]*>\s*Issues\s*</h2>', re.I)
_EA_HEADER_RE = re.compile(r'<h3[^>]*class="[^"]*ea-header[^"]*"[^>]*>(.*?)</h3>', re.S)
_DIGEST_PDF_LINK_RE = re.compile(r'<a\b[^>]*?href="([^"]+\.pdf)"[^>]*>(.*?)</a>', re.S | re.I)
_DIGEST_CONTAINER_RE = re.compile(r"<(h3|li|p)\b[^>]*>(.*?)</\1>", re.S | re.I)
_CURRENT_PREFIX_RE = re.compile(r"^CURRENT\s+ISSUE\s*[|:\-]*\s*", re.I)
_DOWNLOAD_TAG_RE = re.compile(r"\[\s*(?:DOWNLOAD|PDF|VIEW)\s*\]|\bDOWNLOAD\b", re.I)
_GENERIC_LINK_TEXT = {"download", "click here", "pdf", "view", "read more", ""}


def _canon_pdf_url(raw_href: str, source_url: str) -> str:
    joined = urllib.parse.urljoin(source_url, html.unescape(raw_href).strip())
    parsed = urllib.parse.urlsplit(joined)
    netloc = parsed.netloc.lower()
    if netloc in {"idsa.in", "www.idsa.in"}:
        parsed = parsed._replace(scheme="https", netloc="idsa.in")
    return urllib.parse.urlunsplit(parsed)


def _safe_ist_dt(year: int, month: int, day: int) -> dt.datetime:
    # Clamp day down if an upstream typo gives e.g. 31 in a 30-day month.
    for d in range(min(day, 31), 0, -1):
        try:
            return dt.datetime(year, month, d, 12, tzinfo=IST)
        except ValueError:
            continue
    return dt.datetime(year, month, 1, 12, tzinfo=IST)


def _parse_digest_date(label: str, pdf_url: str, year_hint: int | None, now: dt.datetime) -> dt.datetime:
    # Strip Vol/Issue/No numbers first so "Issue 4 April 2026" is not parsed as 4 April.
    cleaned = _VOL_ISSUE_RE.sub(" ", label)
    parsed: dt.datetime | None = None

    dmy_matches = [m for m in _DMY_YEAR_RE.finditer(cleaned) if m.group(2).lower() in _DIGEST_MONTHS]
    if dmy_matches:
        m = dmy_matches[-1]
        parsed = _safe_ist_dt(int(m.group(3)), _DIGEST_MONTHS[m.group(2).lower()], int(m.group(1)))

    if parsed is None:
        mdy_matches = [m for m in _MDY_YEAR_RE.finditer(cleaned) if m.group(1).lower() in _DIGEST_MONTHS]
        if mdy_matches:
            m = mdy_matches[-1]
            parsed = _safe_ist_dt(int(m.group(3)), _DIGEST_MONTHS[m.group(1).lower()], int(m.group(2)))

    if parsed is None:
        range_matches = [
            m
            for m in _MONTH_RANGE_YEAR_RE.finditer(cleaned)
            if m.group(1).lower() in _DIGEST_MONTHS and m.group(2).lower() in _DIGEST_MONTHS
        ]
        if range_matches:
            m = range_matches[-1]
            parsed = _safe_ist_dt(int(m.group(3)), _DIGEST_MONTHS[m.group(2).lower()], 28)

    if parsed is None:
        my_matches = [m for m in _MONTH_YEAR_CI_RE.finditer(cleaned) if m.group(1).lower() in _DIGEST_MONTHS]
        if my_matches:
            m = my_matches[-1]
            parsed = _safe_ist_dt(int(m.group(2)), _DIGEST_MONTHS[m.group(1).lower()], 15)

    if parsed is None and year_hint is not None:
        for tok in re.findall(r"[A-Za-z]+", cleaned):
            mo = _DIGEST_MONTHS.get(tok.lower())
            if mo:
                parsed = _safe_ist_dt(year_hint, mo, 15)
                break

    if parsed is None:
        fm = re.search(r"(\d{1,2})[-_](\d{1,2})[-_]((?:20)?\d{2})(?=\.pdf$)", pdf_url, re.I)
        if fm:
            mo = int(fm.group(2))
            yr = int(fm.group(3))
            yr = 2000 + yr if yr < 100 else yr
            if 1 <= mo <= 12:
                parsed = _safe_ist_dt(yr, mo, int(fm.group(1)))

    if parsed is None:
        parsed = _safe_ist_dt(year_hint, 7, 1) if year_hint else now

    # Future cover months like "December 2026" on Dec 3 must not produce future pubDates.
    return min(parsed, now)


def _extract_digest_links(chunk: str, slug: str, source_url: str) -> list[tuple[str, str]]:
    """Return ordered (pdf_url, issue_label) pairs from an HTML chunk."""
    # Map each enclosing h3/li/p snippet so "[DOWNLOAD]" anchors recover the surrounding title.
    containers: list[tuple[int, int, str]] = []
    for cm in _DIGEST_CONTAINER_RE.finditer(chunk):
        containers.append((cm.start(), cm.end(), clean(cm.group(2))))

    out: list[tuple[str, str]] = []
    for am in _DIGEST_PDF_LINK_RE.finditer(chunk):
        pdf_url = _canon_pdf_url(am.group(1), source_url)
        fname = pdf_url.rsplit("/", 1)[-1].lower()
        if fname in _IGNORED_DIGEST_PDFS:
            continue
        if slug == "daily-media-updates" and fname.startswith("eaem-"):
            continue

        label = clean(am.group(2))
        if label.lower() in _GENERIC_LINK_TEXT or len(label) < 4:
            pos = am.start()
            for start, end, text in containers:
                if start <= pos <= end:
                    label = _DOWNLOAD_TAG_RE.sub("", _CURRENT_PREFIX_RE.sub("", text)).strip(" |:-")
                    break
        label = re.sub(r"\s+", " ", label).strip()
        if not label:
            label = fname.rsplit(".", 1)[0]
        out.append((pdf_url, label))
    return out


def parse_digest_page(
    slug: str,
    series: str,
    html_text: str,
    years: set[str],
    now: dt.datetime,
) -> list[dict]:
    """Parse CURRENT ISSUE and matching year accordions from one IDSA digest page."""
    area_m = _INNER_AREA_RE.search(html_text)
    content = area_m.group(1) if area_m else html_text
    head_m = _ISSUES_HEADING_RE.search(content)
    intro = content[: head_m.start()] if head_m else ""
    body = content[head_m.end() :] if head_m else content
    source_url = f"{BASE}/news-digest/{slug}"

    results: list[dict] = []
    seen_pdfs: set[str] = set()

    def _add(pdf_url: str, label: str, year_hint: int | None, filter_by_years: bool) -> None:
        if pdf_url in seen_pdfs:
            return
        cover_date = _parse_digest_date(label, pdf_url, year_hint, now)
        if filter_by_years and years and str(cover_date.year) not in years:
            return
        seen_pdfs.add(pdf_url)
        results.append(
            {
                "link": pdf_url,
                "pdf": pdf_url,
                "source_url": source_url,
                "series": series,
                "issue_label": label,
                "title": f"{series} — {label}",
                "cover_date": cover_date,
            }
        )

    for pdf_url, label in _extract_digest_links(intro, slug, source_url):
        _add(pdf_url, label, None, filter_by_years=True)

    headers = list(_EA_HEADER_RE.finditer(body))
    if not headers:
        for pdf_url, label in _extract_digest_links(body, slug, source_url):
            _add(pdf_url, label, None, filter_by_years=True)
        return results

    for idx, hm in enumerate(headers):
        ym = YEAR_RE.search(clean(hm.group(1)))
        if not ym:
            continue
        year_str = ym.group(0)
        if years and year_str not in years:
            continue
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(body)
        chunk = body[hm.end() : end]
        for pdf_url, label in _extract_digest_links(chunk, slug, source_url):
            _add(pdf_url, label, int(year_str), filter_by_years=False)

    return results


def collect_digests(
    session: requests.Session,
    now: dt.datetime,
    digests: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """Fetch digest pages for the last two calendar years and sort newest-first."""
    years = {str(now.year), str(now.year - 1)}
    targets = digests if digests is not None else DIGESTS
    ranked: list[tuple[dt.datetime, int, int, dict]] = []
    seen_pdfs: set[str] = set()

    for digest_idx, (slug, series) in enumerate(targets):
        if DIGEST_DELAY > 0 and digest_idx > 0:
            time.sleep(DIGEST_DELAY)
        page_html = fetch(session, f"{BASE}/news-digest/{slug}")
        if not page_html:
            continue
        for item_idx, it in enumerate(parse_digest_page(slug, series, page_html, years, now)):
            if it["pdf"] in seen_pdfs:
                continue
            seen_pdfs.add(it["pdf"])
            ranked.append((it["cover_date"], -digest_idx, -item_idx, it))

    ranked.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    return [row[3] for row in ranked]


def run_digest_feed(session: requests.Session, feed: dict, now: dt.datetime) -> int:
    """Build or incrementally update the consolidated MP-IDSA news-digests feed."""
    print(f"[{feed['key']}]")
    merged = load_published(session, feed["key"])
    had_published = bool(merged)
    candidates = collect_digests(session, now)[: feed["max_items"]]
    new_count = 0

    for rank, it in enumerate(candidates):
        if it["link"] in merged:
            continue
        when = (
            now - dt.timedelta(seconds=rank)
            if had_published
            else min(it["cover_date"], now) - dt.timedelta(seconds=rank)
        )
        merged[it["link"]] = (when, render_item(it, when).strip())
        new_count += 1

    xml, kept = build_feed(feed, merged)
    write_feed(feed, xml, kept)
    print(f"  {feed['key']}: +{new_count} new, feed now {kept}")
    return kept


def main() -> int:
    session = make_session()
    now = dt.datetime.now(IST)
    counts: dict[str, int] = {}
    for feed in FEEDS:
        if ONLY_FEEDS and feed["key"] not in ONLY_FEEDS:
            continue
        runner = run_digest_feed if feed.get("kind") == "digests" else run_feed
        counts[feed["key"]] = runner(session, feed, now)
    print("Done:", counts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
