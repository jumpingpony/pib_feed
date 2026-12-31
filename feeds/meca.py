#!/usr/bin/env python3
"""Build RSS feeds for Made Easy Current Affairs (MECA) — and NextIAS.

Two current-affairs PDF sources that publish no RSS:

  madeeasy-weekly    https://www.madeeasy.in/weekly-current-affairs
        Weekly Current Affairs PDFs, enumerated via Made Easy's GraphQL API
        (https://graph.madeeasy.in/graphql). Item URLs are short-lived signed
        CloudFront links, so CI runs with MECA_ARCHIVE_MODE=archive to mirror
        each PDF to GitHub Releases immediately after discovery.

  nextias-magazine   https://www.nextias.com/current-affairs-magazine
        Monthly Current Affairs magazines. The two latest are direct PDF links;
        the full archive is enumerated via the site's AES-encrypted JSON API.

Item body carries the PDF/form link. As with the Vision IAS feeds, an archive
base can be configured (MECA_ARCHIVE_MODE=archive + MECA_ARCHIVE_BASE_URL) to
point items at archived copies; the sizeable mirroring itself is left to the
deploy job (see DOCS.md on size limits). Made Easy PDFs are served from
`/uploads/Files/`, so they are linked and enclosed like NextIAS.

Output: public/<key>/feed.xml + index.html, merged with the published feed.
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import sys
from email.utils import format_datetime, parsedate_to_datetime
from xml.sax.saxutils import escape

import requests
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.padding import PKCS7

ME = "https://www.madeeasy.in"
ME_WEEKLY = ME + "/weekly-current-affairs"
ME_GRAPHQL = "https://graph.madeeasy.in/graphql"
ME_ORG = "madeeasy"
ME_ROOT_LIST_ID = "cf336534-490e-4924-bdc9-d20bbcadfba1"
ME_LISTS_QUERY = (
    "query GetLists($listId: ID!) { "
    "getLists(listId: $listId) { id name status listContent "
    "{ id contentId type name url sortOrder } } }"
)
NX = "https://www.nextias.com"
NX_MAG = NX + "/current-affairs-magazine"
# NextIAS lists its magazine archive only through an AES-encrypted JSON API
# (both request and response are AES-256-CBC with a key hardcoded in the site
# JS). Replaying it yields every month's real PDF URL, back years — far more
# than the two latest issues linked on the HTML page.
NX_API = "https://appprod.nextias.com/index.php/api/v1/current-affairs-magazine"
NX_KEY = "!*@#)($^%1fgv&C=!*@#)($^%1fgv&C=".encode()
NX_IV = b"gqLOHUioQ0QjhuvI"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36"
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# --- tunables -----------------------------------------------------------------
TIMEOUT = int(os.environ.get("MECA_TIMEOUT", "30"))
RETRIES = int(os.environ.get("MECA_RETRIES", "2"))
OUT_DIR = os.environ.get("MECA_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("MECA_PUBLISHED_BASE_URL", "").strip().rstrip("/")
ARCHIVE_MODE = os.environ.get("MECA_ARCHIVE_MODE", "link").strip().lower()
ARCHIVE_BASE_URL = os.environ.get("MECA_ARCHIVE_BASE_URL", "").strip().rstrip("/")
ARCHIVE_DIR = os.environ.get("ARCHIVE_MANIFEST_DIR", "archive")
# Feed/archive only items published in this year or later (bounds the PDF
# archive size); 2024+ means future years are included automatically.
ARCHIVE_MIN_YEAR = int(os.environ.get("ARCHIVE_MIN_YEAR", "2024"))

MONTHS = {
    m.lower(): i
    for i, m in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1
    )
}
MONTHS_FULL = {
    m.lower(): i
    for i, m in enumerate(
        [
            "January", "February", "March", "April", "May", "June", "July",
            "August", "September", "October", "November", "December",
        ],
        1,
    )
}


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
        except requests.RequestException as e:  # pragma: no cover - network
            last = str(e)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


# --- source scrapers ----------------------------------------------------------
DATE_RANGE_RE = re.compile(
    r"(\d{1,2})\s+([A-Za-z]+)\s*[-\u2013]\s*(\d{1,2})\s+([A-Za-z]+)(?:,?\s*(\d{4}))?"
)
# NextIAS magazine titles: "May, 2026", "June 2025 (THE CRUX)", "January 2026 (THE CRUX)"
NX_TITLE_RE = re.compile(r"([A-Za-z]+)[,]?\s+(20\d\d)")
LIST_YEAR_RE = re.compile(r"\b(20\d\d)\b")


def _month_num(name: str) -> int | None:
    low = name.strip().lower()
    return MONTHS_FULL.get(low) or MONTHS.get(low[:3])


def _me_lists(session: requests.Session, list_id: str) -> list[dict]:
    """Query Made Easy's GraphQL getLists endpoint for one list node."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "organization": ME_ORG,
        "Origin": ME,
        "Referer": ME_WEEKLY,
    }
    payload = {"query": ME_LISTS_QUERY, "variables": {"listId": list_id}}
    last = None
    for _ in range(RETRIES + 1):
        try:
            r = session.post(ME_GRAPHQL, json=payload, headers=headers, timeout=TIMEOUT)
            if r.status_code == 200 and r.text:
                data = r.json().get("data") or {}
                return data.get("getLists") or []
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:  # pragma: no cover - network
            last = str(e)
    if last:
        print(f"  madeeasy graphql failed {list_id}: {last}", file=sys.stderr)
    return []


def _parse_me_date(name: str, list_year: int) -> tuple[dt.datetime | None, str]:
    """Parse a Made Easy weekly item name into its end date and display title."""
    norm = re.sub(r"\s*[-\u2013]\s*", " - ", " ".join(name.split()))
    dm = DATE_RANGE_RE.search(norm)
    if not dm:
        return None, f"Weekly Current Affairs ({norm}, {list_year})"

    start_mon = _month_num(dm.group(2))
    end_mon = _month_num(dm.group(4))
    end_year = int(dm.group(5)) if dm.group(5) else list_year
    if not dm.group(5) and start_mon and end_mon and start_mon > end_mon:
        # Cross-year weeks like "27 Dec - 02 Jan" live under the starting year.
        end_year = list_year + 1

    date = None
    if end_mon:
        try:
            date = dt.datetime(end_year, end_mon, int(dm.group(3)), tzinfo=IST)
        except ValueError:
            date = None
    title = (
        f"Weekly Current Affairs ({norm})"
        if dm.group(5)
        else f"Weekly Current Affairs ({norm}, {end_year})"
    )
    return date, title


def collect_made_easy(session: requests.Session, newest_id: int = 0) -> list[dict]:
    """Enumerate Made Easy weekly PDFs from the GraphQL root -> year -> month tree."""
    years = _me_lists(session, ME_ROOT_LIST_ID)
    out, seen = [], set()
    for year_node in years:
        if year_node.get("status") != 1:
            continue
        ym = LIST_YEAR_RE.search(str(year_node.get("name") or ""))
        if not ym:
            continue
        list_year = int(ym.group(1))
        # Include the year prior to ARCHIVE_MIN_YEAR only if it can spill forward.
        if list_year < ARCHIVE_MIN_YEAR:
            continue
        for month_node in _me_lists(session, str(year_node.get("id") or "")):
            if month_node.get("status") != 1:
                continue
            for item in month_node.get("listContent") or []:
                pdf = (item.get("url") or "").strip()
                name = (item.get("name") or "").strip()
                if not pdf or not name or (item.get("type") or "").lower() != "pdf":
                    continue
                date, title = _parse_me_date(name, list_year)
                if not date:
                    continue
                # YYYYMMDD sorts strictly above legacy numeric filename ids (<= 2277).
                item_id = int(date.strftime("%Y%m%d"))
                if item_id in seen or item_id <= newest_id:
                    continue
                seen.add(item_id)
                out.append(
                    {
                        "id": item_id,
                        "link": ME_WEEKLY,
                        "title": title,
                        "date": date,
                        "pdf": pdf,
                        "archival_name": f"madeeasy_weekly_{date.strftime('%Y-%m-%d')}.pdf",
                    }
                )
    return out


def _nx_enc(obj: dict) -> str:
    data = json.dumps(obj, separators=(",", ":")).encode()
    p = PKCS7(128).padder()
    data = p.update(data) + p.finalize()
    c = Cipher(algorithms.AES(NX_KEY), modes.CBC(NX_IV)).encryptor()
    return base64.b64encode(c.update(data) + c.finalize()).decode()


def _nx_dec(b64: str) -> str:
    raw = base64.b64decode(b64)
    d = Cipher(algorithms.AES(NX_KEY), modes.CBC(NX_IV)).decryptor()
    out = d.update(raw) + d.finalize()
    u = PKCS7(128).unpadder()
    return (u.update(out) + u.finalize()).decode("utf-8", "ignore")


def _nx_page(session: requests.Session, year: int, start: int) -> list[dict]:
    body = _nx_enc({"start_range": start, "month_year": str(year), "lang_type": 0})
    try:
        r = session.post(
            NX_API,
            data=body,
            timeout=TIMEOUT,
            headers={"Content-Type": "text/plain", "Origin": NX, "Referer": NX + "/"},
        )
        if r.status_code != 200 or not r.text:
            return []
        payload = json.loads(_nx_dec(r.text.split(":")[0]))
    except (requests.RequestException, ValueError) as e:  # pragma: no cover - network
        print(f"  nextias api {year}@{start}: {e}", file=sys.stderr)
        return []
    return payload.get("data") or []


def _now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def collect_nextias(session: requests.Session, newest_id: int = 0) -> list[dict]:
    """Enumerate newer magazines, or the bounded archive on a cold start."""
    now = _now_ist()
    this_year = now.year
    out, seen = [], set()
    for year in range(this_year, ARCHIVE_MIN_YEAR - 1, -1):
        start = 0
        while True:
            recs = _nx_page(session, year, start)
            if not recs:
                break
            newer_on_page = 0
            for rec in recs:
                pdf = (rec.get("pdf") or "").strip()
                title_raw = " ".join((rec.get("title") or "").split())
                if not pdf or pdf in seen:
                    continue
                seen.add(pdf)
                tm = NX_TITLE_RE.search(title_raw)
                if not tm:
                    continue
                mon = MONTHS_FULL.get(tm.group(1).lower()) or MONTHS.get(tm.group(1)[:3].lower())
                yr = int(tm.group(2))
                if not mon:
                    continue
                crux = (
                    "crux" in title_raw.lower()
                    or "crux" in pdf.lower()
                    or yr > 2024
                    or (yr == 2024 and mon >= 12)
                )
                item_id = (yr * 100 + mon) * 10 + (1 if crux else 0)
                if item_id <= newest_id:
                    continue
                label = f"Monthly Current Affairs — {tm.group(1).title()} {yr}"
                if crux:
                    label += " (The Crux)"
                # NextIAS releases issues weeks into the next month; stamp
                # incremental discoveries with discovery time so feed readers
                # do not drop them as backdated, while cold starts keep cover dates.
                pub_date = (
                    now - dt.timedelta(seconds=len(out))
                    if newest_id > 0
                    else dt.datetime(yr, mon, 15 if crux else 1, 12, tzinfo=IST)
                )
                out.append(
                    {
                        "id": item_id,
                        "link": pdf,
                        "title": label,
                        "date": pub_date,
                        "pdf": pdf,
                        "archival_name": f"nextias_monthly-current-affairs_{yr}-{mon:02d}"
                        f"{'_crux' if crux else ''}.pdf",
                    }
                )
                newer_on_page += 1
            if len(recs) < 6:
                break
            start += len(recs)
            if start > 120:  # safety bound
                break
    return out


FEEDS = [
    {
        "key": "madeeasy-weekly",
        "title": "Weekly Current Affairs - Made Easy",
        "desc": "Unofficial full-text-PDF feed of Made Easy weekly current-affairs.",
        "link": ME_WEEKLY,
        "collect": collect_made_easy,
        "max_items": 200,
    },
    {
        "key": "nextias-magazine",
        "title": "Monthly Current Affairs Magazine - NextIAS",
        "desc": "Unofficial feed of NextIAS monthly current-affairs magazine PDFs.",
        "link": NX_MAG,
        "collect": collect_nextias,
        "max_items": 120,
    },
]


def archive_base_for(key: str, art: dict) -> str:
    if not ARCHIVE_BASE_URL:
        return ""
    year = art["date"].year if art.get("date") else dt.datetime.now(IST).year
    base = ARCHIVE_BASE_URL
    if "{feed}" in base:
        base = base.format(feed=key, year=year)
    elif "{year}" in base:
        base = base.format(year=year)
    return base


def archive_tag_for(key: str, art: dict) -> str:
    base = archive_base_for(key, art)
    return base.rsplit("/", 1)[-1] if base else "pdf-archive"


def item_pdf_url(key: str, art: dict) -> str | None:
    if art.get("pdf") and ARCHIVE_MODE == "archive" and ARCHIVE_BASE_URL and art.get("archival_name"):
        base = archive_base_for(key, art)
        return f"{base}/{art['archival_name']}"
    return art.get("pdf")


# --- feed I/O -----------------------------------------------------------------
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
GUID_TAG_RE = re.compile(r"<guid[^>]*>([^<]+)</guid>")


def _guid_id(block: str) -> int | None:
    g = GUID_TAG_RE.search(block)
    if not g:
        return None
    m = re.search(r"urn:meca:[^:]+:(\d+)", g.group(1))
    if not m:
        return None
    val = int(m.group(1))
    if "nextias" in g.group(1):
        if val < 1000000:
            crux = "(The Crux)" in block or "(THE CRUX)" in block or val > 202411
            return val * 10 + (1 if crux else 0)
        if val > 2024111 and val % 10 == 0:
            return val + 1
    return val


def load_published(session: requests.Session, key: str) -> dict[int, str]:
    if not PUBLISHED_BASE_URL:
        return {}
    body = fetch(session, f"{PUBLISHED_BASE_URL}/{key}/feed.xml")
    if not body:
        return {}
    items: dict[int, str] = {}
    for m in ITEM_RE.finditer(body):
        block = m.group(0).strip()
        k = _guid_id(block)
        if k is not None:
            items[k] = block
    print(f"  {key}: loaded {len(items)} published items")
    return items


def render_item(key: str, art: dict) -> str:
    pub = art["date"] or dt.datetime.now(IST)
    pdf = item_pdf_url(key, art)
    # guid must be stable across the changing-link cases, so key it by id
    guid = f"urn:meca:{key}:{art['id']}"
    if pdf:
        body = (
            f'<p><a href="{escape(pdf)}">{escape(art["title"])} (PDF)</a></p>\n'
            f'<p>Source: <a href="{escape(art["link"])}">{escape(art["link"])}</a></p>'
        )
        enclosure = f'      <enclosure url="{escape(pdf)}" type="application/pdf" />\n'
    else:  # defensive: collectors always resolve a PDF
        body = (
            f'<p><a href="{escape(art["link"])}">{escape(art["title"])}</a> '
            "— open the Made Easy download form to get the PDF.</p>"
        )
        enclosure = ""
    return (
        "    <item>\n"
        f"      <title>{escape(art['title'])}</title>\n"
        f"      <link>{escape(art['link'])}</link>\n"
        f'      <guid isPermaLink="false">{escape(guid)}</guid>\n'
        f"      <pubDate>{format_datetime(pub)}</pubDate>\n"
        f"{enclosure}"
        f"      <description>{escape(art['title'])} — PDF.</description>\n"
        f"      <content:encoded><![CDATA[{body}]]></content:encoded>\n"
        "    </item>"
    )


PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")


def _block_date(block: str) -> dt.datetime:
    match = PUBDATE_RE.search(block)
    if match:
        try:
            return parsedate_to_datetime(match.group(1).strip())
        except (TypeError, ValueError):
            pass
    return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def build_feed(feed: dict, items_by_id: dict[int, str]) -> str:
    ordered = [
        items_by_id[i]
        for i in sorted(
            items_by_id,
            key=lambda i: (_block_date(items_by_id[i]), i),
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
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{escape(feed['title'])}</title>\n"
        f"    <link>{escape(feed['link'])}</link>\n"
        f"    <description>{escape(feed['desc'])}</description>\n"
        "    <language>en</language>\n"
        f"    <lastBuildDate>{now}</lastBuildDate>\n"
        f"{atom}"
        + "\n".join(ordered)
        + "\n  </channel>\n</rss>\n"
    )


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
def write_manifest(key: str, entries: list[dict]) -> None:
    """Write {name,url} pairs the release uploader should mirror."""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    path = os.path.join(ARCHIVE_DIR, f"{key}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)
    print(f"  {key}: manifest {len(entries)} pdfs -> {path}")


def run_feed(session: requests.Session, feed: dict) -> int:
    print(f"[{feed['key']}]")
    existing = load_published(session, feed["key"])
    # Guard against re-emitting legacy items whose id scheme changed (e.g.
    # madeeasy-weekly switched from filename prefixes like 2277 to YYYYMMDD).
    existing_archival = {
        m.group(0)
        for block in existing.values()
        for m in re.finditer(r"madeeasy_weekly_\d{4}-\d{2}-\d{2}\.pdf", block)
    }
    arts = feed["collect"](session, max(existing, default=0))
    kept_arts, manifest = 0, []
    for art in arts:
        year = art["date"].year if art["date"] else None
        if year is None or year < ARCHIVE_MIN_YEAR:  # only feed/archive from min year on
            continue
        if art.get("archival_name") in existing_archival:
            continue
        existing[art["id"]] = render_item(feed["key"], art).strip()
        kept_arts += 1
        if ARCHIVE_MODE == "archive" and art["pdf"] and art["archival_name"]:
            manifest.append({
                "name": art["archival_name"],
                "url": art["pdf"],
                "tag": archive_tag_for(feed["key"], art),
            })
    if ARCHIVE_MODE == "archive":
        write_manifest(feed["key"], manifest)
    xml = build_feed(feed, existing)
    kept = min(len(existing), feed["max_items"])
    write_feed(feed, xml, kept)
    print(f"  {feed['key']}: fetched {kept_arts}/{len(arts)} in-range, feed now {kept}")
    return kept


def main() -> int:
    session = make_session()
    print(f"ARCHIVE_MODE={ARCHIVE_MODE} min_year={ARCHIVE_MIN_YEAR}")
    counts = {feed["key"]: run_feed(session, feed) for feed in FEEDS}
    print("Done:", counts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
