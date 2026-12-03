#!/usr/bin/env python3
"""Build an unofficial RSS 2.0 feed for the IMF's Finance & Development magazine.

Finance & Development (F&D, ISSN 0015-1947, eLibrary journal series 022) is
published quarterly (March, June, September, December). Both www.imf.org
(Akamai 403) and www.elibrary.imf.org HTML/PDF routes (AWS WAF CAPTCHA) block
automated HTTP clients, while Crossref (api.crossref.org) serves open issue
metadata cleanly from both local hosts and GitHub Actions runners.

Discovery & enrichment:
  1. Query Crossref /journals/0015-1947/works for quarterly issues (>= MIN_YEAR),
     reading title, subtitle, JATS editorial overview, DOI, created timestamp,
     and canonical eLibrary issue URL.
  2. Link the deterministic complete-issue PDF URL on eLibrary
     (`022.<vol>.issue-<iss>-en.pdf`) directly in the item body without
     downloading or mirroring PDF binaries.
  3. Opportunistically probe eLibrary's XML sitemap index (1 non-retried check);
     when reachable (e.g. locally, not behind runner AWS WAF 405), enrich each
     issue with the verified PDF URL from ISSUE-1.xml and the ordered Table of
     Contents from ARTICLE-1.xml, and self-repair the newest item if its TOC
     was indexed after initial issue publication.

Output: public/imf-fandd/feed.xml + public/imf-fandd/index.html, merged with the
already-published feed (IMF_PUBLISHED_BASE_URL) to preserve history and pubDates.
"""
from __future__ import annotations

import calendar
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

CROSSREF_API = "https://api.crossref.org/journals/0015-1947/works"
ELIBRARY_BASE = "https://www.elibrary.imf.org"
SITEMAP_INDEX = f"{ELIBRARY_BASE}/sitemap.xml"

UA = os.environ.get(
    "IMF_UA",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36",
)
HTTP_OK = 200
HTTP_NOT_FOUND = 404
TOC_MARKER = "<!-- imf-toc -->"

# --- tunables -----------------------------------------------------------------
TIMEOUT = int(os.environ.get("IMF_TIMEOUT", "30"))
RETRIES = int(os.environ.get("IMF_RETRIES", "2"))
OUT_DIR = os.environ.get("IMF_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("IMF_PUBLISHED_BASE_URL", "").strip().rstrip("/")
MIN_YEAR = int(os.environ.get("IMF_MIN_YEAR", "2024"))
MAX_ITEMS = int(os.environ.get("IMF_MAX_ITEMS", "50"))
CROSSREF_ROWS = int(os.environ.get("IMF_CROSSREF_ROWS", "20"))
USE_SITEMAP = os.environ.get("IMF_USE_SITEMAP", "1").strip().lower() not in (
    "0",
    "false",
    "no",
)

FEED = {
    "key": "imf-fandd",
    "title": "Finance & Development - IMF (unofficial)",
    "desc": (
        "Unofficial quarterly digest of the IMF's Finance & Development magazine: "
        "issue overview, table of contents when available, and link to the "
        "complete issue PDF."
    ),
    "link": f"{ELIBRARY_BASE}/view/journals/022/022-overview.xml",
    "max_items": MAX_ITEMS,
}

# --- regexes ------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
PARA_SPLIT_RE = re.compile(r"</(?:jats:)?p>|<br\s*/?>", re.I)
XML_ILLEGAL_RE = re.compile(r"[^\x09\x0a\x0d\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]")
ISSUE_PATH_RE = re.compile(r"/view/journals/022/(\d+)/(\d+)/022\.\d+\.issue-\d+-en\.xml$", re.I)
LOC_RE = re.compile(r"<(?:sm:)?loc>([^<]+)</(?:sm:)?loc>", re.I)
URL_BLOCK_RE = re.compile(r"<(?:sm:)?url\b[^>]*>(.*?)</(?:sm:)?url>", re.S | re.I)
TITLE_TAG_RE = re.compile(r"<ifp:title>(.*?)</ifp:title>", re.S | re.I)
ARTICLE_CODE_RE = re.compile(r"/article-A(\d+)-en\.xml$", re.I)
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
GUID_RE = re.compile(r"<guid[^>]*>([^<]+)</guid>")
PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")
STUB_RE = re.compile(r"^finance\s*(?:&|and)?\s*development\b[^.?!]{0,40}$", re.I)


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    """Create a requests session with the project's standard Chrome User-Agent."""
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en"})
    return session


def fetch_json(session: requests.Session, url: str, params: dict | None = None) -> dict | None:
    """GET JSON with retries; return None on HTTP failure or invalid JSON."""
    last = None
    for attempt in range(RETRIES + 1):
        if attempt:
            time.sleep(1.5 * attempt)
        try:
            r = session.get(url, params=params, timeout=TIMEOUT)
            if r.status_code == HTTP_OK:
                return r.json()
            last = f"HTTP {r.status_code}"
            if r.status_code == HTTP_NOT_FOUND:
                return None
        except (requests.RequestException, ValueError) as exc:  # pragma: no cover - network
            last = str(exc)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


def fetch_text(session: requests.Session, url: str) -> str | None:
    """GET UTF-8 text with retries; return None on 404 or repeated errors."""
    last = None
    for attempt in range(RETRIES + 1):
        if attempt:
            time.sleep(1.5 * attempt)
        try:
            r = session.get(url, timeout=TIMEOUT)
            if r.status_code == HTTP_OK and r.text:
                return r.text
            last = f"HTTP {r.status_code}"
            if r.status_code == HTTP_NOT_FOUND:
                return None
        except requests.RequestException as exc:  # pragma: no cover - network
            last = str(exc)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


def fetch_sitemap_xml(session: requests.Session, url: str) -> str | None:
    """Fetch XML sitemap once without retrying WAF/CAPTCHA blocks (403/405)."""
    try:
        r = session.get(url, timeout=TIMEOUT)
        if r.status_code == HTTP_OK and ("<sitemapindex" in r.text or "<urlset" in r.text):
            return r.text
    except requests.RequestException:  # pragma: no cover - network
        pass
    return None


# --- text & XML helpers -------------------------------------------------------
def clean_text(raw: str) -> str:
    """Strip tags, unescape entities, and collapse whitespace."""
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", raw or ""))).replace("\xa0", " ").strip()


def xml_safe(text: str) -> str:
    """Remove characters disallowed by XML 1.0."""
    return XML_ILLEGAL_RE.sub("", text or "")


def cdata(text: str) -> str:
    """Escape XML-illegal characters and CDATA terminators."""
    return xml_safe(text).replace("]]>", "]]]]><![CDATA[>")


def canonical_issue_url(raw_url: str, volume: str, issue: str) -> str:
    """Normalize Crossref or eLibrary issue URLs to one canonical https://www URL."""
    fallback = f"{ELIBRARY_BASE}/view/journals/022/{volume}/{issue}/022.{volume}.issue-{issue}-en.xml"
    if not raw_url:
        return fallback
    parts = urlsplit(raw_url.strip())
    host = parts.netloc.lower()
    if host not in ("elibrary.imf.org", "www.elibrary.imf.org"):
        return fallback
    path = parts.path.rstrip("/")
    if not ISSUE_PATH_RE.search(path):
        return fallback
    return urlunsplit(("https", "www.elibrary.imf.org", path, "", ""))


def issue_pdf_url(issue_url: str) -> str:
    """Derive the deterministic full-issue PDF URL from an eLibrary issue XML URL."""
    if issue_url.endswith("-en.xml"):
        return issue_url[:-7] + "-en.pdf"
    return issue_url


def format_issue_title(title: str, subtitle: str) -> str:
    """Combine Crossref title and subtitle without duplicating the theme."""
    base = clean_text(title)
    sub = clean_text(subtitle)
    if not sub or sub.lower() in base.lower():
        return base
    sep = " — " if ":" in base else ": "
    return f"{base}{sep}{sub}"


def parse_jats_paragraphs(raw_abstract: str, title: str) -> list[str]:
    """Split Crossref JATS abstract into clean, non-stub paragraphs."""
    if not raw_abstract:
        return []
    out: list[str] = []
    title_clean = clean_text(title).lower()
    for chunk in PARA_SPLIT_RE.split(raw_abstract):
        text = clean_text(chunk)
        if not text:
            continue
        if text.lower() == title_clean or STUB_RE.match(text):
            continue
        out.append(text)
    return out


def _date_parts(item: dict) -> tuple[int, int] | None:
    for key in ("published-print", "issued", "published"):
        parts = ((item.get(key) or {}).get("date-parts") or [[]])[0]
        if parts and isinstance(parts[0], int):
            year = parts[0]
            month = parts[1] if len(parts) > 1 and isinstance(parts[1], int) else 1
            return year, max(1, min(12, month))
    return None


def _parse_created_datetime(item: dict, year: int, month: int) -> dt.datetime:
    raw = ((item.get("created") or {}).get("date-time") or "").strip()
    if raw:
        try:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed.astimezone(dt.timezone.utc)
        except ValueError:
            pass
    return dt.datetime(year, month, 1, 12, 0, tzinfo=dt.timezone.utc)


def parse_crossref_items(payload: dict, min_year: int = MIN_YEAR) -> list[dict]:
    """Normalize Crossref /journals/0015-1947/works JSON into issue dicts."""
    items = (payload.get("message") or {}).get("items") or []
    out: list[dict] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict):
            continue
        ym = _date_parts(raw)
        if not ym:
            continue
        year, month = ym
        if year < min_year:
            continue
        vol_raw = str(raw.get("volume") or "").strip()
        iss_raw = str(raw.get("issue") or "").strip()
        if not (vol_raw.isdigit() and iss_raw.isdigit()):
            continue
        vol = vol_raw.zfill(4)
        iss = iss_raw.zfill(3)

        titles = raw.get("title") or []
        subtitles = raw.get("subtitle") or []
        raw_title = titles[0] if titles else f"Finance & Development, {calendar.month_name[month]} {year}"
        raw_sub = subtitles[0] if subtitles else ""
        title = format_issue_title(raw_title, raw_sub)

        primary_url = ((raw.get("resource") or {}).get("primary") or {}).get("URL", "")
        link = canonical_issue_url(primary_url, vol, iss)
        if link in seen:
            continue
        seen.add(link)

        out.append(
            {
                "guid": link,
                "link": link,
                "pdf": issue_pdf_url(link),
                "doi": str(raw.get("DOI") or "").strip(),
                "volume": vol,
                "issue": iss,
                "year": year,
                "month": month,
                "title": title,
                "subtitle": clean_text(raw_sub),
                "date": _parse_created_datetime(raw, year, month),
                "paragraphs": parse_jats_paragraphs(raw.get("abstract") or "", raw_title),
                "articles": [],
            }
        )
    return out


# --- eLibrary sitemap enrichment ----------------------------------------------
def parse_sitemap_index(xml_text: str) -> dict[tuple[int, int, str], str]:
    """Map (year, month, kind) -> sub-sitemap URL for IMFSG ISSUE/ARTICLE sitemaps."""
    out: dict[tuple[int, int, str], str] = {}
    pat = re.compile(r"/sitemap/IMFSG/(\d{4})/(\d{2})/(ISSUE|ARTICLE)-1\.xml$")
    for loc in LOC_RE.findall(xml_text or ""):
        m = pat.search(loc.strip())
        if m:
            out[(int(m.group(1)), int(m.group(2)), m.group(3).upper())] = loc.strip()
    return out


def parse_issue_sitemap_pdf(xml_text: str, volume: str, issue: str) -> str | None:
    """Return the full-issue PDF URL from ISSUE-1.xml when listed."""
    target = f"/view/journals/022/{volume}/{issue}/022.{volume}.issue-{issue}-en.pdf"
    for loc in LOC_RE.findall(xml_text or ""):
        if loc.strip().endswith(target):
            return loc.strip()
    return None


def parse_article_sitemap(xml_text: str, volume: str, issue: str) -> list[dict]:
    """Extract ordered (title, url, pdf) entries for one F&D issue from ARTICLE-1.xml."""
    prefix = f"/view/journals/022/{volume}/{issue}/article-"
    by_code: dict[int, dict] = {}
    for block in URL_BLOCK_RE.findall(xml_text or ""):
        lm = LOC_RE.search(block)
        if not lm:
            continue
        loc = lm.group(1).strip()
        if prefix not in loc:
            continue
        tm = TITLE_TAG_RE.search(block)
        title = clean_text(tm.group(1)) if tm else ""
        cm = re.search(r"/article-A(\d+)-en\.(xml|pdf)$", loc, re.I)
        if not cm:
            continue
        code = int(cm.group(1))
        ext = cm.group(2).lower()
        row = by_code.setdefault(code, {"code": code, "title": "", "url": "", "pdf": ""})
        if title and not row["title"]:
            row["title"] = title
        if ext == "xml":
            row["url"] = loc
        else:
            row["pdf"] = loc
    return [by_code[k] for k in sorted(by_code) if by_code[k]["url"] and by_code[k]["title"]]


def _candidate_months(year: int, month: int) -> list[tuple[int, int]]:
    """Prefer the cover month, then adjacent months in the same year."""
    out = [(year, month)]
    for delta in (-1, 1):
        m = month + delta
        if 1 <= m <= 12:
            out.append((year, m))
    return out


def enrich_from_sitemaps(
    session: requests.Session,
    issues: list[dict],
    target_guids: set[str],
) -> None:
    """Opportunistically add verified PDFs and TOCs from eLibrary sitemaps."""
    if not USE_SITEMAP or not target_guids:
        return
    index_xml = fetch_sitemap_xml(session, SITEMAP_INDEX)
    if not index_xml:
        return
    sitemaps = parse_sitemap_index(index_xml)
    if not sitemaps:
        return

    cache: dict[str, str | None] = {}

    def get_sub(key: tuple[int, int, str]) -> str | None:
        url = sitemaps.get(key)
        if not url:
            return None
        if url not in cache:
            cache[url] = fetch_sitemap_xml(session, url)
        return cache[url]

    for iss in issues:
        if iss["guid"] not in target_guids:
            continue
        for y, m in _candidate_months(iss["year"], iss["month"]):
            ixml = get_sub((y, m, "ISSUE"))
            if ixml:
                pdf = parse_issue_sitemap_pdf(ixml, iss["volume"], iss["issue"])
                if pdf:
                    iss["pdf"] = pdf
            axml = get_sub((y, m, "ARTICLE"))
            if axml:
                articles = parse_article_sitemap(axml, iss["volume"], iss["issue"])
                if articles:
                    iss["articles"] = articles
                    break


# --- feed I/O & rendering -----------------------------------------------------
def load_published(session: requests.Session, key: str) -> dict[str, str]:
    """Load existing <item> blocks keyed by GUID from the published feed."""
    if not PUBLISHED_BASE_URL:
        return {}
    body = fetch_text(session, f"{PUBLISHED_BASE_URL}/{key}/feed.xml")
    if not body:
        return {}
    items: dict[str, str] = {}
    for match in ITEM_RE.finditer(body):
        block = match.group(0).strip()
        gm = GUID_RE.search(block)
        if gm:
            items[html.unescape(gm.group(1)).strip()] = block
    print(f"  {key}: loaded {len(items)} published items")
    return items


def _block_date(block: str) -> dt.datetime:
    match = PUBDATE_RE.search(block)
    if match:
        try:
            parsed = parsedate_to_datetime(match.group(1).strip())
            return parsed.astimezone(dt.timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
        except (TypeError, ValueError):
            pass
    return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def _needs_toc_repair(block: str) -> bool:
    return TOC_MARKER not in block


def render_body(issue: dict) -> str:
    """Render issue HTML body with complete PDF link, overview, and optional TOC."""
    month_name = calendar.month_name[issue["month"]]
    vol_num = int(issue["volume"])
    iss_num = int(issue["issue"])
    parts = [
        f"<p><strong>Finance &amp; Development</strong> · Volume {vol_num}, "
        f"Issue {iss_num} ({escape(month_name)} {issue['year']})"
        + (
            f' · <strong>DOI:</strong> <a href="https://doi.org/{escape(issue["doi"])}">'
            f'{escape(issue["doi"])}</a>'
            if issue.get("doi")
            else ""
        )
        + "</p>",
        f'<p><strong>Complete issue PDF:</strong> '
        f'<a href="{escape(issue["pdf"])}">Download full issue PDF</a> · '
        f'<a href="{escape(issue["link"])}">Issue page (IMF eLibrary)</a></p>',
    ]
    if issue.get("paragraphs"):
        parts.append("<h3>Issue Overview</h3>")
        for para in issue["paragraphs"]:
            parts.append(f"<p>{escape(para)}</p>")
    if issue.get("articles"):
        parts.append(TOC_MARKER)
        parts.append("<h3>Table of Contents</h3>")
        rows = []
        for art in issue["articles"]:
            pdf_tail = (
                f' (<a href="{escape(art["pdf"])}">PDF</a>)' if art.get("pdf") else ""
            )
            rows.append(
                f'<li><a href="{escape(art["url"])}">{escape(art["title"])}</a>{pdf_tail}</li>'
            )
        parts.append("<ol>\n" + "\n".join(rows) + "\n</ol>")
    return "\n".join(parts)


def render_item(issue: dict, pub_override: dt.datetime | None = None) -> str:
    """Render one RSS 2.0 <item> block for a quarterly F&D issue."""
    pub = pub_override or issue["date"]
    month_name = calendar.month_name[issue["month"]]
    vol_num = int(issue["volume"])
    iss_num = int(issue["issue"])
    desc = (
        f"{issue['title']} — Vol. {vol_num}, Issue {iss_num} ({month_name} {issue['year']}). "
        "Complete issue PDF linked inside."
    )
    body = render_body(issue)
    return (
        "    <item>\n"
        f"      <title>{escape(xml_safe(issue['title']))}</title>\n"
        f"      <link>{escape(issue['link'])}</link>\n"
        f'      <guid isPermaLink="true">{escape(issue["guid"])}</guid>\n'
        f"      <pubDate>{format_datetime(pub)}</pubDate>\n"
        f"      <description>{escape(xml_safe(desc))}</description>\n"
        f"      <content:encoded><![CDATA[{cdata(body)}]]></content:encoded>\n"
        "    </item>"
    )


def build_feed(items_by_guid: dict[str, str]) -> str:
    """Sort merged items newest-first and wrap them in an RSS 2.0 channel."""
    ordered = [
        items_by_guid[guid]
        for guid in sorted(
            items_by_guid,
            key=lambda g: (_block_date(items_by_guid[g]), g),
            reverse=True,
        )
    ][: FEED["max_items"]]
    now = format_datetime(dt.datetime.now(dt.timezone.utc))
    self_url = f"{PUBLISHED_BASE_URL}/{FEED['key']}/feed.xml" if PUBLISHED_BASE_URL else ""
    atom = (
        f'    <atom:link href="{escape(self_url)}" rel="self" type="application/rss+xml" />\n'
        if self_url
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{escape(FEED['title'])}</title>\n"
        f"    <link>{escape(FEED['link'])}</link>\n"
        f"    <description>{escape(FEED['desc'])}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{atom}"
        + "\n".join(ordered)
        + "\n  </channel>\n</rss>\n"
    )


def write_feed(xml: str, count: int) -> None:
    """Write public/imf-fandd/feed.xml and index.html."""
    directory = os.path.join(OUT_DIR, FEED["key"])
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "feed.xml"), "w", encoding="utf-8") as handle:
        handle.write(xml)
    with open(os.path.join(directory, "index.html"), "w", encoding="utf-8") as handle:
        handle.write(
            "<!doctype html><meta charset='utf-8'>"
            f"<title>{escape(FEED['title'])}</title>"
            f"<h1>{escape(FEED['title'])}</h1>"
            f"<p>{escape(FEED['desc'])}</p>"
            "<p>Subscribe: <a href='feed.xml'>feed.xml</a></p>"
            f"<p>{count} items. Rebuilt automatically.</p>"
        )


# --- main ---------------------------------------------------------------------
def run(session: requests.Session) -> int:
    """Fetch issues, merge with published history, and write the feed."""
    print(f"[{FEED['key']}]")
    existing = load_published(session, FEED["key"])
    payload = fetch_json(
        session,
        CROSSREF_API,
        params={"sort": "published", "order": "desc", "rows": CROSSREF_ROWS},
    )
    if payload is None:
        if existing:
            kept = min(len(existing), FEED["max_items"])
            write_feed(build_feed(existing), kept)
            print(f"  {FEED['key']}: source unavailable, kept {kept} published items")
            return 0
        print(f"  {FEED['key']}: Crossref fetch failed with no published fallback", file=sys.stderr)
        return 1

    issues = parse_crossref_items(payload)
    newest_published_guid = (
        max(existing, key=lambda g: (_block_date(existing[g]), g)) if existing else None
    )
    targets = {iss["guid"] for iss in issues if iss["guid"] not in existing}
    if newest_published_guid and _needs_toc_repair(existing[newest_published_guid]):
        targets.add(newest_published_guid)

    enrich_from_sitemaps(session, issues, targets)

    added = 0
    repaired = 0
    for iss in issues:
        guid = iss["guid"]
        if guid not in existing:
            existing[guid] = render_item(iss).strip()
            added += 1
        elif guid == newest_published_guid and iss["articles"] and _needs_toc_repair(existing[guid]):
            existing[guid] = render_item(iss, pub_override=_block_date(existing[guid])).strip()
            repaired += 1

    if not existing:
        print(f"  {FEED['key']}: no issues found >= {MIN_YEAR}", file=sys.stderr)
        return 1

    kept = min(len(existing), FEED["max_items"])
    write_feed(build_feed(existing), kept)
    print(f"  {FEED['key']}: +{added} new, repaired {repaired}, feed now {kept}")
    return 0


def main() -> int:
    session = make_session()
    return run(session)


if __name__ == "__main__":
    raise SystemExit(main())
