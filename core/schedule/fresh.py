"""Read dated public headlines on the desktop. No LLM, search query or user URL leaves the machine."""
from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
import html
from http.client import HTTPException
import re
from urllib.parse import urlsplit
import urllib.request
from xml.etree import ElementTree


# The model may select a feed, never an arbitrary URL, redirect, credential or query string.
FEEDS = {
    "tech": ("IT之家", "https://www.ithome.com/rss/", ("www.ithome.com",)),
    "ai": ("arXiv · AI", "https://rss.arxiv.org/rss/cs.AI", ("arxiv.org",)),
    "github": ("GitHub", "https://blog.github.com/changelog/feed/", ("blog.github.com", "github.blog")),
    "science": ("NASA", "https://www.nasa.gov/feed/", ("www.nasa.gov", "science.nasa.gov")),
    "world": ("联合国新闻", "https://news.un.org/feed/subscribe/zh/news/all/rss.xml", ("news.un.org",)),
    "business": ("36氪", "https://www.36kr.com/feed", ("36kr.com", "www.36kr.com")),
    "digital": ("Solidot", "https://www.solidot.org/index.rss", ("www.solidot.org", "solidot.org")),
}
_LIMIT = 2 * 1024 * 1024


class SourceUnavailable(RuntimeError):
    pass


class _LocalFeedOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fetch(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalFeedOnly())
    req = urllib.request.Request(url, headers={"User-Agent": "JarvisRSS/1.0"})
    with opener.open(req, timeout=8) as response:
        return response.read(_LIMIT + 1)


def _timestamp(value):
    try:
        stamp = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        stamp = datetime.strptime(value, "%Y-%m-%d %H:%M:%S %z")
    if stamp.tzinfo is None:
        raise ValueError("Undated item")
    return stamp.timestamp()


def _plain(text):
    return " ".join(re.sub(r"<[^>]{0,512}>|https?://\S+", " ", html.unescape(text)).split())


def collect(plan, now: datetime) -> str:
    source = plan.get("source")
    if source not in FEEDS:
        raise SourceUnavailable()
    name, url, hosts = FEEDS[source]
    try:
        data = _fetch(url)
        if len(data) > _LIMIT or b"\0" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise SourceUnavailable()
        root = ElementTree.fromstring(data.decode("utf-8-sig"))
    except (OSError, ValueError, HTTPException, ElementTree.ParseError) as exc:
        raise SourceUnavailable() from exc
    terms = [s.strip().casefold() for s in plan["terms"].split("|") if s.strip()]
    end = now.timestamp()
    start = max(end - 86400, plan.get("checked_at", 0))
    rows = {}
    dated = False
    for item in root.iter("item"):
        link = (item.findtext("link") or "").strip()
        title = _plain(item.findtext("title") or "")
        try:
            parts = urlsplit(link)
            published = _timestamp(item.findtext("pubDate") or "")
        except (OSError, ValueError, OverflowError):
            continue
        if (not title or parts.scheme != "https" or parts.netloc not in hosts or len(link) > 210
                or not link.isascii() or not link.isprintable() or any(x in link for x in (" ", "\\", "<", ">"))
                or published > end):
            continue
        dated = True
        if published <= start:
            continue
        content = (title + " " + _plain(item.findtext("description") or "")).casefold()
        if terms and "*" not in terms and not any(term in content for term in terms):
            continue
        rows[link] = (published, title[:82])
    if not dated:
        raise SourceUnavailable()
    lines = [f"{name} · 本机查新 {now:%m-%d %H:%M}"]
    for link, (published, title) in sorted(rows.items(), key=lambda pair: -pair[1][0])[:3]:
        lines.append(f"{datetime.fromtimestamp(published):%m-%d %H:%M}  {title}\n{link}")
    if not rows:
        lines.append("本次查阅的近 24 小时条目中没有新的匹配内容。")
    return "\n\n".join(lines)
