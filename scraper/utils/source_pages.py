import re
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup


class CloudflareChallenge(RuntimeError):
    pass


def check_challenge(url, marker, html):
    # The header also identifies localized pages and challenges returned with HTTP 200.
    if (marker or "").strip().lower() == "challenge" or re.search(
        r"<title\b[^>]*>\s*(?:Just a moment(?:\.{3}|…)?|Checking your browser[^<]*)\s*</title>",
        html, re.IGNORECASE,
    ):
        raise CloudflareChallenge(f"Cloudflare challenge at {url}")


def checked_response(response):
    check_challenge(str(response.url), response.headers.get("cf-mitigated"), response.text)
    return response


def is_sakuranovel(url):
    parts = urlsplit(url)
    return parts.scheme in {"http", "https"} and parts.hostname in {"sakuranovel.id", "www.sakuranovel.id"}


def sakuranovel_series(html, url):
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one(".series-title h2")
    if not heading or not heading.get_text(strip=True):
        raise ValueError(f"Missing series title or chapter list at {url}")

    chapters = []
    seen = set()
    for anchor in soup.select(".series-flexright li a[href]"):
        href = urldefrag(urljoin(url, anchor["href"])).url
        if not is_sakuranovel(href) or href in seen or href.rstrip("/") == url.rstrip("/"):
            continue
        label = anchor.select_one("span") or anchor
        title = label.get_text(" ", strip=True)
        if title:
            seen.add(href)
            chapters.append({"title": title, "url": href})

    if not chapters:
        raise ValueError(f"Empty chapter list at {url}")
    chapters.reverse()  # SakuraNovel lists the newest chapter first.
    cover = soup.select_one(".series-thumb img")
    src = (cover.get("data-src") or cover.get("src")) if cover else None
    cover_url = urljoin(url, src) if src else None
    return heading.get_text(" ", strip=True), cover_url, None, chapters
