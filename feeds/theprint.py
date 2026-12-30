#!/usr/bin/env python3
"""Build full-text RSS feeds for ThePrint sections (theprint.in).

ThePrint's WordPress REST API (/wp-json/wp/v2/posts) and most category feeds are
now behind a Cloudflare Managed Challenge on datacenter runners, while
individual article pages serve complete HTML via Chrome TLS impersonation
(`curl_cffi`) or Google's translation relay (`theprint-in.translate.goog`).

Discovery combines three unchallenged surfaces:

    1. https://theprint.in/googlenews.xml          newest ~500 posts (system curl)
    2. https://theprint.in/sitemap_index.xml       latest post-sitemap (system curl)
    3. https://theprint.in/category/<slug>/feed/   opportunistic when unchallenged
    4. Google News RSS (site:theprint.in/<slug>)   long-tail / weekly columns
       decoded via DotsSplashUi batchexecute

Articles are routed to feeds by URL path prefix and filtered by JSON-LD
`datePublished` (within TP_DAYS, default 21) so CMS bulk re-saves never
re-enter the feed. Full bodies are extracted from `div.tdb_single_content` ->
`div.tdb-block-inner` (merging `#postexcerpt` + `#postcontent` on clipped
articles) and paired with the primary author + bio from JSON-LD `Person`.

Feeds (matching the sections subscribed in Inoreader):

    theprint-national-interest
    theprint-essential
    theprint-50-word-edit
    theprint-diplomacy
    theprint-past-forward
    theprint-opinion

Output: public/<key>/feed.xml + index.html, merged with TP_PUBLISHED_BASE_URL.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from xml.sax.saxutils import escape

import requests

try:
    from curl_cffi import requests as creq
except ImportError:  # pragma: no cover - optional fallback for stripped envs
    creq = None

BASE = "https://theprint.in"
RELAY_BASE = "https://theprint-in.translate.goog"
GNEWS_SITEMAP = f"{BASE}/googlenews.xml"
SITEMAP_INDEX = f"{BASE}/sitemap_index.xml"
USERS_API = BASE + "/wp-json/wp/v2/users/{uid}"
GNEWS_RSS = "https://news.google.com/rss/search"
GNEWS_BATCH = "https://news.google.com/_/DotsSplashUi/data/batchexecute"
RELAY_PARAMS = {"_x_tr_sl": "auto", "_x_tr_tl": "en", "_x_tr_hl": "en"}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.7922.76 Safari/537.36"
)
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

# --- global tunables ----------------------------------------------------------
DAYS = int(os.environ.get("TP_DAYS", "21"))
TIMEOUT = int(os.environ.get("TP_TIMEOUT", "30"))
RETRIES = int(os.environ.get("TP_RETRIES", "2"))
MAX_ITEMS = int(os.environ.get("TP_MAX_ITEMS", "300"))
MAX_FETCH = int(os.environ.get("TP_MAX_FETCH", "80"))
GNEWS_DECODE_MAX = int(os.environ.get("TP_GNEWS_DECODE_MAX", "40"))
DELAY = float(os.environ.get("TP_DELAY", "0.25"))
USER_DELAY = float(os.environ.get("TP_USER_DELAY", "0.5"))
AUTHOR_BIO_LEN = 300
OUT_DIR = os.environ.get("TP_OUT_DIR", "public")
PUBLISHED_BASE_URL = os.environ.get("TP_PUBLISHED_BASE_URL", "").strip().rstrip("/")

FEEDS = [
    {
        "key": "theprint-national-interest",
        "cat": 5,
        "prefix": "/national-interest/",
        "title": "National Interest - ThePrint",
        "desc": "Unofficial full-text feed of ThePrint National Interest.",
        "section": BASE + "/category/national-interest/",
    },
    {
        "key": "theprint-essential",
        "cat": 63904,
        "prefix": "/theprint-essential/",
        "title": "Essential - ThePrint",
        "desc": "Unofficial full-text feed of ThePrint Essential explainers.",
        "section": BASE + "/category/theprint-essential/",
    },
    {
        "key": "theprint-50-word-edit",
        "cat": 109887,
        "prefix": "/50-word-edit/",
        "title": "50-Word Edit - ThePrint",
        "desc": "Unofficial full-text feed of ThePrint 50-Word Edit.",
        "section": BASE + "/category/50-word-edit/",
    },
    {
        "key": "theprint-diplomacy",
        "cat": 102046,
        "prefix": "/diplomacy/",
        "title": "Diplomacy - ThePrint",
        "desc": "Unofficial full-text feed of ThePrint Diplomacy.",
        "section": BASE + "/category/diplomacy/",
    },
    {
        "key": "theprint-past-forward",
        "cat": 8606,
        "prefix": "/past-forward/",
        "title": "PastForward - ThePrint",
        "desc": "Unofficial full-text feed of ThePrint PastForward.",
        "section": BASE + "/category/past-forward/",
    },
    {
        "key": "theprint-opinion",
        "cat": 5799,
        "prefix": "/opinion/",
        "title": "Opinion - ThePrint",
        "desc": "Unofficial full-text feed of ThePrint Opinion.",
        "section": BASE + "/category/opinion/",
    },
]

CF_CHALLENGE_MARKERS = ("<title>Just a moment", "cf-browser-verification", "Enable JavaScript and cookies to continue")


# --- http ---------------------------------------------------------------------
def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en"})
    return s


def make_cffi_session():
    if creq is None:
        return None
    return creq.Session(impersonate="chrome")


def is_challenged(text: str) -> bool:
    if not text:
        return True
    head = text[:2000]
    return any(m in head for m in CF_CHALLENGE_MARKERS)


def fetch_json(session: requests.Session, url: str, params: dict) -> list | dict | None:
    last = None
    for _ in range(RETRIES + 1):
        try:
            r = session.get(url, params=params, timeout=TIMEOUT)
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except (requests.RequestException, ValueError) as e:
            last = str(e)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


def fetch_text(session: requests.Session, url: str) -> str | None:
    last = None
    for _ in range(RETRIES + 1):
        try:
            r = session.get(url, timeout=TIMEOUT)
            if r.status_code == 200 and r.text:
                return r.text
            if r.status_code == 404:
                return None
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = str(e)
    if last:
        print(f"  fetch failed {url}: {last}", file=sys.stderr)
    return None


def fetch_via_curl(url: str) -> str | None:
    """Fetch XML sitemaps via system curl (avoids Python TLS tarpits on sitemaps)."""
    try:
        proc = subprocess.run(
            ["curl", "-sS", "-L", "--max-time", str(TIMEOUT), "-A", UA, url],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT + 5,
        )
        if proc.returncode == 0 and proc.stdout and not is_challenged(proc.stdout):
            return proc.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def fetch_cffi(cffi_session, url: str) -> str | None:
    if cffi_session is None:
        return None
    try:
        r = cffi_session.get(url, timeout=TIMEOUT)
        if r.status_code == 200 and r.text and not is_challenged(r.text):
            return r.text
    except Exception:
        pass
    return None


def relay_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.netloc.lower() in ("theprint.in", "www.theprint.in"):
        return urlunsplit(("https", "theprint-in.translate.goog", parts.path, urlencode(RELAY_PARAMS), ""))
    return url


def fetch_article_html(session: requests.Session, cffi_session, url: str) -> str | None:
    """Fetch full article HTML via curl_cffi, falling back to translate.goog."""
    html_text = fetch_cffi(cffi_session, url)
    if html_text and ("tdb_single_content" in html_text or "ld+json" in html_text):
        return html_text

    r_url = relay_url(url)
    for _ in range(RETRIES):
        try:
            r = session.get(r_url, timeout=TIMEOUT)
            if r.status_code == 200 and r.text and not is_challenged(r.text):
                if "tdb_single_content" in r.text or "ld+json" in r.text:
                    return r.text
        except requests.RequestException:
            pass
        time.sleep(1.0)
    return None


# --- url & text helpers -------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
PROMO_RE = re.compile(r"^\s*(also read|read more|related|disclaimer)\s*:", re.I)
ALLOWED = {
    "p", "h2", "h3", "h4", "blockquote", "ul", "ol", "li", "a", "em", "strong",
    "b", "i", "br", "figure", "img", "figcaption",
}


def strip_tags(s: str) -> str:
    return WS_RE.sub(" ", html.unescape(TAG_RE.sub(" ", s)).replace("\xa0", " ")).strip()


def canonical_url(url: str) -> str:
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("http", "https"):
        return ""
    host = parts.netloc.lower()
    if host == "theprint-in.translate.goog":
        host = "theprint.in"
    elif host == "www.theprint.in":
        host = "theprint.in"
    path = parts.path
    if not path.endswith("/"):
        path += "/"
    return urlunsplit(("https", host, path, "", ""))


def clean_relayed_href(href: str) -> str:
    """Unwrap translate.goog proxy parameters on internal links."""
    href = html.unescape(href).strip()
    if href.startswith("/"):
        return urljoin(BASE, href)
    parts = urlsplit(href)
    if parts.netloc.lower() == "theprint-in.translate.goog":
        q = [(k, v) for k, v in parse_qsl(parts.query) if not k.startswith("_x_tr_")]
        return urlunsplit(("https", "theprint.in", parts.path, urlencode(q), parts.fragment))
    if parts.netloc.lower().endswith(".translate.goog"):
        # External links relayed by Google Translate keep original host in query or subdomain.
        q = [(k, v) for k, v in parse_qsl(parts.query) if not k.startswith("_x_tr_")]
        orig_host = parts.netloc[: -len(".translate.goog")].replace("-", ".")
        return urlunsplit(("https", orig_host, parts.path, urlencode(q), parts.fragment))
    return href


def normalize_title_key(title: str) -> str:
    cleaned = re.sub(r"\s*[-–|]\s*ThePrint\s*$", "", title or "", flags=re.I)
    return re.sub(r"[^a-z0-9]+", "", cleaned.lower())


def _clean_img(m: re.Match) -> str:
    tag = m.group(0)
    src = (
        re.search(r'\bdata-lazy-src="([^"]+)"', tag)
        or re.search(r'\bdata-src="([^"]+)"', tag)
        or re.search(r'\bsrc="([^"]+)"', tag)
    )
    if not src:
        return ""
    src_val = html.unescape(src.group(1)).strip()
    if not src_val or src_val.startswith("data:"):
        return ""
    alt = re.search(r'\balt="([^"]*)"', tag)
    alt_attr = escape(html.unescape(alt.group(1))) if alt else ""
    return (
        f'<img src="{escape(clean_relayed_href(src_val))}" alt="{alt_attr}" '
        'style="max-width:100%;height:auto;" />'
    )


def _figure(fragment: str) -> str:
    img = re.search(r"<img\b[^>]*>", fragment, re.I)
    if not img:
        return ""
    cleaned_img = _clean_img(img)
    if not cleaned_img:
        return ""
    out = cleaned_img
    cap = re.search(r"<figcaption[^>]*>(.*?)</figcaption>", fragment, re.S | re.I)
    if cap:
        text = strip_tags(cap.group(1))
        if text:
            out += f"<figcaption>{escape(text)}</figcaption>"
    return f"<figure>{out}</figure>"


def _drop_promos(s: str) -> str:
    def repl(m: re.Match) -> str:
        return "" if PROMO_RE.match(strip_tags(m.group(0))) else m.group(0)

    return re.sub(r"<p\b.*?</p>", repl, s, flags=re.S | re.I)


def sanitize_body(raw: str) -> str:
    s = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    s = re.sub(r"<(script|style|iframe|ins|embed|noscript|svg)\b.*?</\1>", "", s, flags=re.S | re.I)
    s = _drop_promos(s)
    s = re.sub(r"<figure\b.*?</figure>", lambda m: _figure(m.group(0)), s, flags=re.S | re.I)
    s = re.sub(r"</?span\b[^>]*>", "", s, flags=re.I)
    s = re.sub(r"<(strong|em|b|i|br|figure|figcaption)\b[^>]*>", r"<\1>", s, flags=re.I)
    s = re.sub(r"<img\b[^>]*>", _clean_img, s, flags=re.I)
    s = re.sub(r"<(p|h2|h3|h4|blockquote|ul|ol|li)\b[^>]*>", r"<\1>", s, flags=re.I)
    s = re.sub(
        r'<a\b[^>]*\bhref="([^"]+)"[^>]*>(.*?)</a>',
        lambda m: f'<a href="{escape(clean_relayed_href(m.group(1)))}">{m.group(2)}</a>',
        s,
        flags=re.S | re.I,
    )
    s = re.sub(
        r"</?([a-zA-Z0-9]+)[^>]*>",
        lambda m: m.group(0) if m.group(1).lower() in ALLOWED else "",
        s,
    )
    s = re.sub(r"<hr\b[^>]*/?>", "", s, flags=re.I)
    s = re.sub(r"<p>\s*(?:&nbsp;|\s)*</p>", "", s, flags=re.I)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


# --- TagDiv HTML extraction ---------------------------------------------------
VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
SKIP_BODY_TAGS = frozenset({"script", "style", "noscript", "svg", "iframe", "ins", "embed", "button"})
SKIP_BODY_CLASSES = frozenset(
    {
        "code-block",
        "conversion-box",
        "td-a-ad",
        "tdc-a-ad",
        "show-more",
        "ap-m-clip-expand",
        "sharedaddy",
        "jp-relatedposts",
        "tp-subscribe-box",
    }
)


class _TdbBodyParser(HTMLParser):
    """Extract inner HTML from `div.tdb_single_content > div.tdb-block-inner`."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[tuple[str, bool, str]] = []
        self.in_content_wrap = False
        self.in_inner = False
        self.parts: list[str] = []
        self._p_open = False

    def _is_skipping(self) -> bool:
        return any(s for _, s, _ in self.stack)

    def _close_dangling_p(self) -> None:
        if self._p_open:
            self.parts.append("</p>")
            self._p_open = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())
        is_void = tag in VOID_TAGS

        role = ""
        if not self.in_content_wrap and tag == "div" and "tdb_single_content" in classes:
            self.in_content_wrap = True
            role = "wrap"
        elif self.in_content_wrap and not self.in_inner and tag == "div" and "tdb-block-inner" in classes:
            self.in_inner = True
            role = "inner"

        skip = self._is_skipping() or (
            self.in_inner
            and (tag in SKIP_BODY_TAGS or bool(classes & SKIP_BODY_CLASSES))
        )

        if not is_void:
            self.stack.append((tag, skip, role))

        if not self.in_inner or skip or role == "inner":
            return

        if tag in ("h2", "h3", "h4", "blockquote", "ul", "ol", "figure"):
            self._close_dangling_p()
        elif tag == "p":
            self._close_dangling_p()
            self._p_open = True

        if tag == "div":
            return

        if is_void:
            attr_str = "".join(f' {k}="{escape(v)}"' for k, v in attrs if v is not None)
            self.parts.append(f"<{tag}{attr_str} />")
        else:
            attr_str = "".join(f' {k}="{escape(v)}"' for k, v in attrs if v is not None)
            self.parts.append(f"<{tag}{attr_str}>")

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS or not self.stack:
            return
        popped_role = ""
        was_skip = False
        while self.stack:
            top_tag, top_skip, top_role = self.stack.pop()
            if top_tag == tag:
                popped_role = top_role
                was_skip = top_skip
                break

        if popped_role == "inner":
            self._close_dangling_p()
            self.in_inner = False
            return
        if popped_role == "wrap":
            self.in_content_wrap = False
            return
        if not self.in_inner or was_skip or tag == "div":
            return
        if tag == "p":
            if self._p_open:
                self.parts.append("</p>")
                self._p_open = False
            return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self.in_inner and not self._is_skipping():
            self.parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if self.in_inner and not self._is_skipping():
            self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self.in_inner and not self._is_skipping():
            self.parts.append(f"&#{name};")


def _extract_jsonld(raw_html: str) -> tuple[dict, dict]:
    """Return (article_node, person_node) from Yoast JSON-LD @graph."""
    article: dict = {}
    person: dict = {}
    for m in re.finditer(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", raw_html, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        nodes = data.get("@graph") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if not isinstance(node, dict):
                continue
            ntype = node.get("@type")
            types = ntype if isinstance(ntype, list) else [ntype]
            if not article and any(t in ("Article", "NewsArticle", "ReportageNewsArticle") for t in types):
                article = node
            if not person and "Person" in types:
                person = node
    return article, person


def parse_article_html(raw_html: str, url: str) -> dict | None:
    """Parse title, pub_dt, author, bio, and sanitized body from article HTML."""
    extractor = _TdbBodyParser()
    extractor.feed(raw_html)
    extractor.close()
    body = sanitize_body("".join(extractor.parts))
    if not body or "<p>" not in body:
        return None

    article, person = _extract_jsonld(raw_html)
    title = strip_tags(str(article.get("headline") or ""))
    if not title:
        m = re.search(r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"']([^\"']+)[\"']", raw_html, re.I)
        if not m:
            m = re.search(r"<title[^>]*>(.*?)</title>", raw_html, re.S | re.I)
        title = strip_tags(m.group(1)) if m else ""
        title = re.sub(r"\s*[-–|]\s*ThePrint\s*$", "", title, flags=re.I)
    if not title:
        return None

    raw_dt = str(article.get("datePublished") or "").strip()
    if not raw_dt:
        m = re.search(
            r"<meta[^>]+property=[\"']article:published_time[\"'][^>]+content=[\"']([^\"']+)[\"']",
            raw_html,
            re.I,
        )
        raw_dt = m.group(1).strip() if m else ""
    if not raw_dt:
        return None

    try:
        pub_dt = dt.datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
        if pub_dt.tzinfo is None:
            pub_dt = pub_dt.replace(tzinfo=IST)
        else:
            pub_dt = pub_dt.astimezone(IST)
    except ValueError:
        return None

    author = strip_tags(str(person.get("name") or ""))
    if not author:
        m = re.search(r"<meta[^>]+name=[\"']author[\"'][^>]+content=[\"']([^\"']+)[\"']", raw_html, re.I)
        author = strip_tags(m.group(1)) if m else ""
    bio = strip_tags(str(person.get("description") or ""))
    if len(bio) > AUTHOR_BIO_LEN:
        bio = bio[:AUTHOR_BIO_LEN].rsplit(" ", 1)[0] + "…"

    id_m = GUID_ID_RE.search(url)
    if not id_m:
        return None

    return {
        "id": int(id_m.group(1)),
        "url": canonical_url(url),
        "title": title,
        "pub_dt": pub_dt,
        "author": author,
        "bio": bio,
        "body": body,
    }


# --- bylines (kept for unit-test compatibility) -------------------------------
def fetch_user(session: requests.Session, uid: int) -> dict:
    data = fetch_json(
        session, USERS_API.format(uid=uid), {"_fields": "id,name,slug,description"}
    )
    return data if isinstance(data, dict) else {}


def resolve_author(
    session: requests.Session, post: dict, cache: dict[int, dict]
) -> tuple[str, str]:
    """Primary author name and their bio line (the only byline the site shows)."""
    uid = post.get("author")
    if not isinstance(uid, int) or not uid:
        return "", ""
    if uid not in cache:
        time.sleep(USER_DELAY)
        cache[uid] = fetch_user(session, uid)
    user = cache[uid]
    name = str(user.get("name", "")).strip()
    bio = strip_tags(str(user.get("description", "")))
    if len(bio) > AUTHOR_BIO_LEN:
        bio = bio[:AUTHOR_BIO_LEN].rsplit(" ", 1)[0] + "…"
    return name, bio


# --- discovery ----------------------------------------------------------------
def parse_sitemap_urls(xml_text: str) -> list[str]:
    if not xml_text or is_challenged(xml_text):
        return []
    return [canonical_url(u) for u in re.findall(r"<loc>([^<]+)</loc>", xml_text) if canonical_url(u)]


def parse_rss_links(xml_text: str) -> list[str]:
    if not xml_text or is_challenged(xml_text):
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out: list[str] = []
    for item in root.findall("./channel/item"):
        link = canonical_url(item.findtext("link") or "")
        if link:
            out.append(link)
    return out


def decode_gnews_url(session: requests.Session, gnews_link: str) -> str:
    """Resolve a news.google.com/rss/articles/... wrapper link to its canonical URL."""
    try:
        w = session.get(gnews_link, timeout=TIMEOUT)
        if w.status_code != 200 or not w.text:
            return ""
        m = re.search(r'data-p="([^"]+)"', w.text)
        if not m:
            return ""
        obj = json.loads(html.unescape(m.group(1)).replace("%.@.", '["garturlreq",'))
        req_payload = json.dumps(
            [[["Fbv4je", json.dumps(["garturlreq", obj[1], obj[2], obj[-2], obj[-1]]), None, "generic"]]]
        )
        res = session.post(
            GNEWS_BATCH,
            data={"f.req": req_payload},
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            timeout=TIMEOUT,
        )
        if res.status_code != 200:
            return ""
        u_m = re.search(r'https://theprint\.in/[^"\\]+', res.text)
        return canonical_url(u_m.group(0)) if u_m else ""
    except (requests.RequestException, ValueError, IndexError):
        return ""


def discover_pool(session: requests.Session, cffi_session) -> list[str]:
    """Collect candidate article URLs from googlenews.xml + newest post-sitemap."""
    urls: list[str] = []
    seen: set[str] = set()

    def _add(url: str) -> None:
        cu = canonical_url(url)
        if cu and cu not in seen and GUID_ID_RE.search(cu):
            seen.add(cu)
            urls.append(cu)

    gnews_xml = fetch_via_curl(GNEWS_SITEMAP)
    for u in parse_sitemap_urls(gnews_xml or ""):
        _add(u)

    sm_index = fetch_via_curl(SITEMAP_INDEX)
    post_sitemaps = [u for u in re.findall(r"<loc>([^<]+)</loc>", sm_index or "") if "post-sitemap" in u]
    if post_sitemaps:
        latest_sm = fetch_via_curl(post_sitemaps[-1])
        for u in reversed(parse_sitemap_urls(latest_sm or "")):
            _add(u)

    # Opportunistic per-section RSS (succeeds when Cloudflare edge cache is warm).
    for feed in FEEDS:
        rss_url = feed["section"].rstrip("/") + "/feed/"
        rss_xml = fetch_cffi(cffi_session, rss_url)
        for u in parse_rss_links(rss_xml or ""):
            _add(u)

    return urls


def discover_gnews_section(
    session: requests.Session,
    feed: dict,
    existing_ids: set[int],
    existing_titles: set[str],
    cutoff: dt.datetime,
) -> list[str]:
    """Backfill section URLs from Google News RSS, skipping known titles/old items."""
    prefix = feed["prefix"].strip("/")
    try:
        r = session.get(
            GNEWS_RSS,
            params={
                "q": f"site:theprint.in/{prefix} when:{DAYS}d",
                "hl": "en-IN",
                "gl": "IN",
                "ceid": "IN:en",
            },
            timeout=TIMEOUT,
        )
        if r.status_code != 200 or not r.text:
            return []
        root = ET.fromstring(r.content)
    except (requests.RequestException, ET.ParseError):
        return []

    pending: list[tuple[dt.datetime, str]] = []
    for item in root.findall("./channel/item"):
        pub_raw = (item.findtext("pubDate") or "").strip()
        pub_ist = cutoff
        if pub_raw:
            try:
                pub_dt = parsedate_to_datetime(pub_raw)
                if pub_dt.tzinfo is None:
                    pub_dt = pub_dt.replace(tzinfo=dt.timezone.utc)
                pub_ist = pub_dt.astimezone(IST)
                if pub_ist < cutoff:
                    continue
            except (TypeError, ValueError):
                pass
        tkey = normalize_title_key(item.findtext("title") or "")
        if tkey and tkey in existing_titles:
            continue
        link = (item.findtext("link") or "").strip()
        if link:
            pending.append((pub_ist, link))

    # Google News RSS is relevance-ordered; decode newest items first so
    # recent days are never starved by older matches under GNEWS_DECODE_MAX.
    pending.sort(key=lambda pair: pair[0], reverse=True)

    out: list[str] = []
    for decoded, (_, link) in enumerate(pending):
        if decoded >= GNEWS_DECODE_MAX:
            break
        if DELAY > 0 and decoded > 0:
            time.sleep(DELAY)
        real_url = decode_gnews_url(session, link)
        if not real_url or feed["prefix"] not in real_url:
            continue
        id_m = GUID_ID_RE.search(real_url)
        if id_m and int(id_m.group(1)) not in existing_ids:
            out.append(real_url)
    return out


# --- feed I/O -----------------------------------------------------------------
ITEM_RE = re.compile(r"<item>.*?</item>", re.S)
GUID_ID_RE = re.compile(r"/(\d+)/?\s*$")
PUBDATE_RE = re.compile(r"<pubDate>([^<]+)</pubDate>")
TITLE_RE = re.compile(r"<title>([^<]+)</title>")


def _block_date(block: str) -> dt.datetime:
    m = PUBDATE_RE.search(block)
    if m:
        try:
            return parsedate_to_datetime(m.group(1).strip())
        except (TypeError, ValueError):
            pass
    return dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def load_published(session: requests.Session, key: str) -> dict[int, str]:
    body = None
    local_path = os.path.join(OUT_DIR, key, "feed.xml")
    if os.path.exists(local_path):
        try:
            with open(local_path, encoding="utf-8") as f:
                body = f.read()
        except Exception:
            pass
    if not body and PUBLISHED_BASE_URL:
        body = fetch_text(session, f"{PUBLISHED_BASE_URL}/{key}/feed.xml")
    if not body:
        return {}
    items: dict[int, str] = {}
    for m in ITEM_RE.finditer(body):
        block = m.group(0)
        g = re.search(r"<guid[^>]*>([^<]+)</guid>", block)
        id_m = GUID_ID_RE.search(g.group(1).strip()) if g else None
        if id_m:
            items[int(id_m.group(1))] = block.strip()
    print(f"  {key}: loaded {len(items)} published items")
    return items


def render_item(post: dict, author: str = "", bio: str = "") -> str:
    if "title" in post and isinstance(post["title"], dict):
        title = strip_tags(post["title"]["rendered"])
        link = post["link"]
        date = dt.datetime.fromisoformat(post["date"]).replace(tzinfo=IST)
        body = sanitize_body(post["content"]["rendered"])
    else:
        title = post["title"]
        link = post["url"]
        date = post["pub_dt"]
        body = post["body"]
        author = author or post.get("author", "")
        bio = bio or post.get("bio", "")

    summary = strip_tags(body)
    if len(summary) > 500:
        summary = summary[:500].rsplit(" ", 1)[0] + "…"
    if author:
        header = f"<p><strong>{escape(author)}</strong></p>"
        if bio:
            header += f"\n<p><em>{escape(bio)}</em></p>"
        body = f"{header}\n{body}"
    creator = f"      <dc:creator>{escape(author)}</dc:creator>\n" if author else ""
    return (
        "    <item>\n"
        f"      <title>{escape(title)}</title>\n"
        f"      <link>{escape(link)}</link>\n"
        f'      <guid isPermaLink="true">{escape(link)}</guid>\n'
        f"{creator}"
        f"      <pubDate>{format_datetime(date)}</pubDate>\n"
        f"      <description>{escape(summary)}</description>\n"
        f"      <content:encoded><![CDATA[{body}]]></content:encoded>\n"
        "    </item>"
    )


def build_feed(feed: dict, items: dict[int, str]) -> str:
    ordered = [
        items[i]
        for i in sorted(items, key=lambda i: (_block_date(items[i]), i), reverse=True)
    ][:MAX_ITEMS]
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
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        f"    <title>{escape(feed['title'])}</title>\n"
        f"    <link>{escape(feed['section'])}</link>\n"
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
def run_feed(
    session: requests.Session,
    cffi_session,
    feed: dict,
    pool_urls: list[str],
    cutoff: dt.datetime,
) -> int:
    print(f"[{feed['key']}]")
    existing = load_published(session, feed["key"])
    existing_ids = set(existing)
    existing_titles = {
        normalize_title_key(html.unescape(m.group(1)))
        for block in existing.values()
        for m in [TITLE_RE.search(block)]
        if m
    }

    candidates: list[str] = []
    seen_ids: set[int] = set()

    def _add_candidate(u: str) -> None:
        id_m = GUID_ID_RE.search(u)
        if not id_m:
            return
        pid = int(id_m.group(1))
        if pid in existing_ids or pid in seen_ids:
            return
        seen_ids.add(pid)
        candidates.append(u)

    for u in pool_urls:
        if f"theprint.in{feed['prefix']}" in u:
            _add_candidate(u)

    for u in discover_gnews_section(session, feed, existing_ids, existing_titles, cutoff):
        _add_candidate(u)

    print(f"  {feed['key']}: {len(candidates)} candidate URLs")
    found = 0
    for idx, url in enumerate(candidates[:MAX_FETCH]):
        if DELAY > 0 and idx > 0:
            time.sleep(DELAY)
        page_html = fetch_article_html(session, cffi_session, url)
        if not page_html:
            continue
        parsed = parse_article_html(page_html, url)
        if not parsed or parsed["pub_dt"] < cutoff:
            continue
        existing[parsed["id"]] = render_item(parsed).strip()
        found += 1

    xml = build_feed(feed, existing)
    kept = min(len(existing), MAX_ITEMS)
    write_feed(feed, xml, kept)
    print(f"  {feed['key']}: added {found}, feed now {kept}")
    return kept


def main() -> int:
    session = make_session()
    cffi_session = make_cffi_session()
    cutoff = dt.datetime.now(IST) - dt.timedelta(days=DAYS)
    pool_urls = discover_pool(session, cffi_session)
    print(f"[theprint] pool discovered {len(pool_urls)} URLs")
    counts = {}
    for feed in FEEDS:
        counts[feed["key"]] = run_feed(session, cffi_session, feed, pool_urls, cutoff)
    print("Done:", counts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
