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
    if (response.status_code == 403 and "cf-error-details" in response.text
            and "cloudflare" in response.headers.get("server", "").lower()):
        raise CloudflareChallenge(f"Cloudflare blocked the request (HTTP 403) at {response.url}")
    return response


def is_sakuranovel(url):
    parts = urlsplit(url)
    return parts.scheme in {"http", "https"} and parts.hostname in {"sakuranovel.id", "www.sakuranovel.id"}


def is_meionovels(url):
    parts = urlsplit(url)
    return parts.scheme in {"http", "https"} and parts.hostname in {"meionovels.com", "www.meionovels.com"}


def meionovels_series(html, url):
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one("#konten h1")
    listing = soup.select_one("#daftar-chapter")
    if not heading or not heading.get_text(strip=True) or not listing:
        raise ValueError(f"Missing Meionovels series title or chapter list at {url}")

    volumes = {}
    for button in listing.select("h3 button[aria-controls]"):
        label = button.get_text(" ", strip=True)
        volumes[button["aria-controls"]] = re.split(r"\s+\d+\s+chapter\b", label, flags=re.I)[0]

    seen = set()
    chapters = []
    for anchor in listing.select('a[id^="ch-"][href]'):
        href = urldefrag(urljoin(url, anchor["href"])).url
        if not is_meionovels(href) or href in seen:
            continue
        panel = anchor.find_parent(id=lambda value: value in volumes)
        volume = volumes[panel["id"]] if panel else ""
        date = anchor.find("time")
        if date:
            date.decompose()
        label = anchor.get_text(" ", strip=True)
        if not label:
            raise ValueError(f"Missing Meionovels chapter title at {href}")
        title = f"{volume} · {label}" if volume else label
        chapters.append({"title": title, "url": href})
        seen.add(href)

    if not chapters:
        raise ValueError(f"Empty chapter list at {url}")
    cover = soup.select_one('#konten img[alt^="Cover "]')
    src = (cover.get("data-src") or cover.get("src")) if cover else None
    return heading.get_text(" ", strip=True), urljoin(url, src) if src else None, None, chapters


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
