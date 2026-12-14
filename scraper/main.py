import os
import re
import sys
import time
import queue
import random
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import urljoin, urlsplit
import requests
from html import unescape as html_unescape

try:
    from dotenv import load_dotenv
    load_dotenv()
    load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
except ImportError:
    pass

import psycopg2
from psycopg2 import pool
from utils.source_pages import (
    CloudflareChallenge, check_challenge, checked_response,
    is_meionovels, is_sakuranovel, meionovels_series, sakuranovel_series,
)
from utils.storage import SupabaseStorage

# --- curl_cffi setup (fast fallback when no CF challenge) ---
CFFI_AVAILABLE = False
CFFI_IMPERSONATE = None
cffi_session = None

try:
    from curl_cffi import requests as cffi_requests
    CFFI_AVAILABLE = True
    # Test which impersonate profiles are available
    # Sometimes edge or safari bypasses CF better than chrome on datacenter IPs
    for profile in ["chrome120", "edge99", "safari15_5", "chrome110", "chrome"]:
        try:
            cffi_session = cffi_requests.Session(impersonate=profile)
            CFFI_IMPERSONATE = profile
            break
        except Exception:
            continue
    if not cffi_session:
        # Session without impersonate as last resort
        cffi_session = cffi_requests.Session()
        print(f"WARNING: curl_cffi loaded but no impersonate profile available. Using plain session.")
    else:
        print(f"INFO: curl_cffi loaded successfully. Using impersonate profile: {CFFI_IMPERSONATE}")
except ImportError:
    print("WARNING: curl_cffi not installed. Falling back to requests (Cloudflare may block).")
except Exception as e:
    print(f"WARNING: curl_cffi failed to initialize: {e}. Falling back to requests.")

# Fallback: plain requests session
if cffi_session is None:
    cffi_session = requests.Session()
    cffi_session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.5',
    })

# --- antibrow (anti-detect browser) setup ---
ANTIBROW_AVAILABLE = False
_antibrow_browser = None  # Shared browser session (lazy-initialized)
_antibrow_lock = threading.Lock()  # Thread-safe browser access

try:
    from antibrow import launch
    ANTIBROW_AVAILABLE = True
    print("INFO: Browser fallback available for rendering pages.")
except ImportError:
    print("WARNING: antibrow not installed. Run: pip install antibrow")
    print("         Scraper will rely on curl_cffi only (may get blocked by Cloudflare).")
except Exception as e:
    print(f"WARNING: antibrow failed to load: {e}")


def _get_antibrow_browser():
    """Get or create a shared antibrow browser session (thread-safe, lazy init).
    
    Uses a single persistent profile so the session stays logged in and 
    cookies accumulate across requests — just like a real user.
    """
    global _antibrow_browser
    
    with _antibrow_lock:
        if _antibrow_browser is not None:
            # Check if browser is still alive
            try:
                _ = _antibrow_browser.pages
                return _antibrow_browser
            except Exception:
                print("[antibrow] Previous session died. Restarting...")
                _antibrow_browser = None
        
        if not ANTIBROW_AVAILABLE:
            return None
        
        try:
            # Ensure virtual display on headless Linux if DISPLAY is not set
            if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
                import shutil
                import subprocess
                if shutil.which("Xvfb"):
                    try:
                        print("[antibrow] No $DISPLAY found. Starting Xvfb on :99...")
                        subprocess.Popen(
                            ["Xvfb", ":99", "-screen", "0", "1280x1024x24", "-ac"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
                        os.environ["DISPLAY"] = ":99"
                        time.sleep(1)
                    except Exception as err:
                        print(f"[antibrow] Warning: Could not start Xvfb: {err}")

            api_key = os.environ.get("ANTIBROW_API_KEY") or os.environ.get("ANTI_DETECT_BROWSER_KEY")
            print("[antibrow] Launching anti-detect browser (real device fingerprint)...")
            launch_kwargs = dict(
                profile="ln-reader-scraper",
                headless=True,
                temporary=True,       # Don't clutter the profile manager
                focus_window=False,    # Don't steal focus
                os="windows",          # Real Windows Chrome persona
                args=["--fp-cdp-attach-iframes"],  # Access cross-origin Turnstile iframes
            )
            if api_key:
                launch_kwargs["api_key"] = api_key
            proxy = os.environ.get("PROXY_URL")
            if proxy:
                launch_kwargs["proxy"] = proxy
            _antibrow_browser = launch(**launch_kwargs)
            persona_os = getattr(_antibrow_browser.persona, "os", "windows")
            print(f"[antibrow] Browser ready (profile={launch_kwargs.get('profile')}, OS={persona_os}).")
            return _antibrow_browser
        except Exception as e:
            print(f"[antibrow] Failed to launch: {e}")
            _antibrow_browser = None
            return None


def _close_antibrow_browser():
    """Close the shared antibrow browser session."""
    global _antibrow_browser
    with _antibrow_lock:
        if _antibrow_browser is not None:
            try:
                _antibrow_browser.close()
            except Exception:
                pass
            _antibrow_browser = None


def clean_database_url(raw_url: str) -> str:
    """Sanitize, unquote, and validate PostgreSQL connection URL."""
    if not raw_url:
        return ""
    
    url = raw_url.strip()
    
    # Strip quotes if wrapped: "..." or '...'
    while (url.startswith('"') and url.endswith('"')) or (url.startswith("'") and url.endswith("'")):
        url = url[1:-1].strip()
    
    # Strip 'psql ' if user copied the psql command directly from Supabase dashboard
    if url.startswith("psql "):
        url = url[5:].strip()
        while (url.startswith('"') and url.endswith('"')) or (url.startswith("'") and url.endswith("'")):
            url = url[1:-1].strip()

    # Strip 'DATABASE_URL=' if user copied assignment
    if url.startswith("DATABASE_URL="):
        url = url[13:].strip()
        while (url.startswith('"') and url.endswith('"')) or (url.startswith("'") and url.endswith("'")):
            url = url[1:-1].strip()

    # If password contains unescaped '#', encode it to '%23'
    m = re.match(r'^(postgres(?:ql)?://[^:]+:)([^@]+)(@.+)$', url)
    if m:
        prefix, password, suffix = m.groups()
        if '#' in password:
            password = password.replace('#', '%23')
            url = f"{prefix}{password}{suffix}"

    # Auto-reconstruct if only password was passed in DATABASE_URL secret
    if not (url.startswith("postgresql://") or url.startswith("postgres://")):
        if not ("@" in url or "host=" in url or " " in url):
            print("INFO: DATABASE_URL seems to contain only a password. Auto-reconstructing full Supabase connection string...")
            encoded_pw = url.replace('#', '%23')
            url = f"postgresql://postgres.nqcpkhmhozaxeyzryupk:{encoded_pw}@aws-1-ap-southeast-2.pooler.supabase.com:6543/postgres"
        else:
            raise ValueError(
                "DATABASE_URL secret is invalid: It must start with 'postgresql://'. "
                "Format: postgresql://postgres.nqcpkhmhozaxeyzryupk:<PASSWORD>@aws-1-ap-southeast-2.pooler.supabase.com:6543/postgres"
            )

    return url

# Configuration from environment variables
DATABASE_URL = clean_database_url(os.environ.get("DATABASE_URL", ""))
NOVEL_URL = os.environ.get("NOVEL_URL") # Provided via GitHub Actions dispatch
WORKERS = int(os.environ.get("WORKERS", "1"))  # Configurable workers (default 1 to prevent rate-limiting)
HEADLESS = os.environ.get("HEADLESS", "true").lower() == "true"  # Set to false locally to bypass CF
BATCH_SIZE = 5
MAX_CHAPTER_RETRIES = 3  # Retry failed chapters with exponential backoff

# Configure Database Pool
if not DATABASE_URL:
    raise ValueError("DATABASE_URL environment variable is required")

db_pool = psycopg2.pool.ThreadedConnectionPool(
    1, 10,
    dsn=DATABASE_URL
)

# Configure Supabase Storage (for storage-first save system)
storage = SupabaseStorage()


# Tracking counters (thread-safe)
stats_lock = threading.Lock()
stats = {'scraped': 0, 'storage_saved': 0, 'db_saved': 0, 'failed': 0}


SPAM_PHRASES = [
    "Tolong donasinya atau bisa klik-klik",
    "dukung kami di",
    "klik iklan",
    "trakteer",
    "donasi",
    "sociabuzz",
    "discord.gg",
    "baca juga",
    "follow instagram",
    "facebook page",
    "join discord",
    "situs resmi",
    "update tercepat",
    "baca di meionovels"
]


def normalize(t):
    return re.sub(r'\s+', ' ', t).strip()


def is_spam(text):
    t = text.lower()
    for s in SPAM_PHRASES:
        if s.lower() in t:
            return True
    return False


def smart_split(blocks):
    result = []
    
    # Filter spam and normalize
    filtered = []
    for b in blocks:
        if b.get("type") == "text":
            t = normalize(b.get("content", ""))
            if not t or is_spam(t):
                continue
            filtered.append({"type": "text", "content": t})
        elif b.get("type") == "title":
            t = normalize(b.get("content", ""))
            if not t or is_spam(t):
                continue
            filtered.append({"type": "title", "content": t})
        elif b.get("type") == "image":
            filtered.append(b)

    text_found = False
    for b in filtered:
        if b["type"] == "text":
            t = b["content"]
            
            # Sub-chapter logic: First text block is often a subtitle
            is_first_text = not text_found
            text_found = True
            
            if len(t) < 100 and (t.upper() == t or t.lower().startswith("bab ") or t.lower().startswith("chapter ") or is_first_text):
                result.append({"type": "title", "content": t})
            elif t.startswith("\u201c") or t.startswith('"'):
                result.append({"type": "dialog", "content": t})
            else:
                result.append({"type": "paragraph", "content": t})

        elif b["type"] == "title":
            result.append({"type": "title", "content": b["content"]})
            
        elif b["type"] == "image":
            result.append(b)

    return result


def extract_blocks_from_html(html_text, page_url=None):
    """Parse the chapter body into ordered text and illustration blocks."""
    from bs4 import BeautifulSoup, Comment
    soup = BeautifulSoup(html_text, 'html.parser')
    if page_url and is_meionovels(page_url):
        container = soup.select_one("article .reader-inner")
    elif page_url and is_sakuranovel(page_url):
        container = soup.select_one(".entry-content")
        if container:
            for item in container.select("nav, .entry-pagination, .reader-settings, ins, form, button"):
                item.decompose()
            for paragraph in container.select("p"):
                if "baca novel lain di sakuranovel" in paragraph.get_text(" ", strip=True).lower():
                    paragraph.decompose()
    else:
        container = soup.select_one('.reading-content')
    if not container:
        return []

    blocks = []
    def walk(node):
        if not node or isinstance(node, Comment):
            return
        if getattr(node, 'name', None) in ['script', 'style', 'iframe', 'noscript', 'a']:
            return
            
        if getattr(node, 'name', None) == 'img':
            src = node.get('data-src') or node.get('data-lazy-src') or node.get('src')
            if src and 'base64' not in src:
                blocks.append({'type': 'image', 'src': urljoin(page_url, src) if page_url else src})
            return
            
        if getattr(node, 'name', None) in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']:
            t = node.get_text().strip()
            if t:
                blocks.append({'type': 'title', 'content': t})
            return
            
        if getattr(node, 'name', None) == 'p':
            imgs = node.find_all('img')
            if imgs:
                for child in node.children:
                    if isinstance(child, Comment):
                        continue
                    if hasattr(child, 'name') and child.name:
                        walk(child)
                    else:
                        t = str(child).strip()
                        if t and len(t) > 1:
                            blocks.append({'type': 'text', 'content': t})
            else:
                t = node.get_text().strip()
                if t:
                    blocks.append({'type': 'text', 'content': t})
            return
            
        for child in getattr(node, 'children', []):
            if isinstance(child, Comment):
                continue
            if hasattr(child, 'name') and child.name:
                walk(child)
            else:
                t = str(child).strip()
                if t and len(t) > 1:
                    blocks.append({'type': 'text', 'content': t})

    walk(container)
    return smart_split(blocks) if blocks else []


def cffi_get(url, timeout=20):
    """Make a GET request using curl_cffi session (with impersonation if available)."""
    return checked_response(cffi_session.get(url, timeout=timeout))


def cffi_post(url, headers=None, timeout=20):
    return checked_response(cffi_session.post(url, headers=headers, timeout=timeout))


def source_response(url):
    response = checked_response(requests.get(url, timeout=30))
    response.raise_for_status()
    return response


def _antibrow_get_page_html(url, wait_for_selector=None, timeout=30):
    """Load a page and reject challenge responses before extracting content."""
    browser = _get_antibrow_browser()
    if browser is None:
        return None, None
    
    page = browser.new_page()
    try:
        response = page.goto(url, timeout=timeout * 1000, wait_until="domcontentloaded")
        marker = response.headers.get("cf-mitigated") if response else None
        check_challenge(url, marker, page.content())

        # Wait for actual content if selector specified
        if wait_for_selector:
            try:
                page.wait_for_selector(wait_for_selector, timeout=10000)
            except Exception:
                pass  # Content might be loaded differently
        
        # Small delay for any lazy-loaded content
        time.sleep(random.uniform(0.5, 1.5))
        
        html = page.content()
        check_challenge(url, None, html)
        return html, page
        
    except Exception as e:
        page.close()
        if isinstance(e, CloudflareChallenge):
            raise
        print(f"  [antibrow] Navigation error: {e}")
        return None, None


def scrape_chapter(url):
    if is_sakuranovel(url) or is_meionovels(url):
        response = source_response(url)
        return extract_blocks_from_html(response.text, str(response.url))

    base_delay = 2.0
    
    # --- Strategy 1: curl_cffi (fast path) ---
    for attempt in range(MAX_CHAPTER_RETRIES):
        try:
            delay = random.uniform(0.5, 1.5) + (base_delay * attempt)
            time.sleep(delay)
            
            r = cffi_get(url, timeout=20)
            
            if r.status_code == 200:
                if 'reading-content' not in r.text:
                    print(f"  [CFFI] No .reading-content found (attempt {attempt+1}/{MAX_CHAPTER_RETRIES})")
                    continue
                
                blocks = extract_blocks_from_html(r.text)
                if blocks and len(blocks) > 0:
                    if attempt > 0:
                        print(f"  [CFFI] Succeeded on retry {attempt+1}")
                    return blocks
                else:
                    print(f"  [CFFI] Empty blocks after parsing (attempt {attempt+1})")
            else:
                print(f"  [CFFI] HTTP {r.status_code} (attempt {attempt+1}/{MAX_CHAPTER_RETRIES})")
                if attempt < MAX_CHAPTER_RETRIES - 1:
                    backoff = base_delay * (2 ** attempt) + random.uniform(1, 3)
                    time.sleep(backoff)
                    
        except CloudflareChallenge:
            raise
        except Exception as e:
            print(f"  [CFFI] Error: {e} (attempt {attempt+1}/{MAX_CHAPTER_RETRIES})")
            if attempt < MAX_CHAPTER_RETRIES - 1:
                backoff = base_delay * (2 ** attempt) + random.uniform(1, 3)
                time.sleep(backoff)
    
    # Try rendering the chapter if the HTTP response did not yield content.
    if ANTIBROW_AVAILABLE:
        print(f"  [antibrow] curl_cffi failed, using anti-detect browser for: {url}")
        
        for attempt in range(2):  # 2 attempts with antibrow
            try:
                html, page = _antibrow_get_page_html(url, wait_for_selector='.reading-content')
                
                if page is not None:
                    try:
                        if html and 'reading-content' in html:
                            blocks = extract_blocks_from_html(html)
                            if blocks and len(blocks) > 0:
                                print(f"  [antibrow] Successfully scraped chapter (attempt {attempt+1})")
                                return blocks
                            else:
                                print(f"  [antibrow] Empty blocks after parsing (attempt {attempt+1})")
                        else:
                            print(f"  [antibrow] No .reading-content in page (attempt {attempt+1})")
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
                else:
                    print(f"  [antibrow] Failed to get page (attempt {attempt+1})")
                    
                if attempt < 1:
                    time.sleep(random.uniform(2, 4))
                    
            except CloudflareChallenge:
                raise
            except Exception as e:
                print(f"  [antibrow] Error: {e} (attempt {attempt+1})")
                if attempt < 1:
                    time.sleep(random.uniform(2, 4))
    
    return []


def db_writer(insert_queue):
    conn = db_pool.getconn()
    cur = conn.cursor()

    buffer = []
    try:
        while True:
            item = insert_queue.get()
            if item is not None:
                buffer.append(item)
            if buffer and (item is None or len(buffer) >= BATCH_SIZE):
                flush_batch(cur, buffer)
                conn.commit()
                with stats_lock:
                    stats['db_saved'] += len(buffer)
                    stats['scraped'] += len(buffer)
                buffer.clear()
            if item is None:
                break
    finally:
        cur.close()
        db_pool.putconn(conn)


def flush_batch(cur, batch):
    all_rows = []
    chapter_ids = []
    for chapter_id, blocks in batch:
        chapter_ids.append(chapter_id)
        for pos, b in enumerate(blocks):
            all_rows.append((
                chapter_id,
                b.get("type"),
                b.get("content"),
                b.get("src"),
                pos
            ))
    if all_rows:
        cur.execute("DELETE FROM public.contents WHERE chapter_id = ANY(%s::uuid[])", (chapter_ids,))
        cur.executemany(
            "INSERT INTO public.contents(chapter_id, type, content, image_url, position) VALUES(%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
            all_rows
        )
        cur.execute(
            "UPDATE public.chapters SET is_scraped = true WHERE id = ANY(%s::uuid[])",
            (chapter_ids,)
        )


def worker(q, novel_id, insert_queue, challenged):
    conn = db_pool.getconn()
    cur = conn.cursor()

    # Check storage availability once per worker
    storage_full = storage.enabled and storage.is_storage_full()
    if storage_full:
        print("WARNING: Storage is near capacity. New content will be saved to database instead.")

    while not challenged.is_set():
        try:
            idx, ch = q.get_nowait()
        except queue.Empty:
            break

        print(f"SCRAPE: [{idx}] {ch['title']}")

        try:
            blocks = scrape_chapter(ch["url"])
            
            if blocks and len(blocks) > 0:
                # Upsert chapter metadata (without marking is_scraped yet)
                cur.execute(
                    "INSERT INTO public.chapters(novel_id, title, chapter_index) VALUES(%s, %s, %s) ON CONFLICT (novel_id, chapter_index) DO UPDATE SET title = EXCLUDED.title RETURNING id",
                    (novel_id, ch["title"], idx)
                )
                res = cur.fetchone()
                if res:
                    cid = str(res[0])
                    conn.commit()
                else:
                    cur.execute("SELECT id FROM public.chapters WHERE novel_id = %s AND chapter_index = %s", (novel_id, idx))
                    cid = str(cur.fetchone()[0])
                    conn.commit()

                # Storage-first save: try storage, fallback to DB
                saved_to_storage = False
                if storage.enabled and not storage_full:
                    saved_to_storage = storage.upload_chapter(str(novel_id), cid, blocks)
                
                if saved_to_storage:
                    # Content is in storage — clean up DB contents and mark is_scraped = true
                    cur.execute("DELETE FROM public.contents WHERE chapter_id = %s", (cid,))
                    cur.execute("UPDATE public.chapters SET is_scraped = true WHERE id = %s", (cid,))
                    conn.commit()
                    with stats_lock:
                        stats['storage_saved'] += 1
                        stats['scraped'] += 1
                    print(f"SUCCESS (STORAGE): [{idx}] {ch['title']} ({len(blocks)} blocks)")
                else:
                    insert_queue.put((cid, blocks))
            else:
                raise ValueError("No chapter content found")

        except Exception as e:
            if isinstance(e, CloudflareChallenge):
                challenged.set()
            conn.rollback()
            with stats_lock:
                stats['failed'] += 1
            print(f"FAILED on {ch['title']}: {e}")

        q.task_done()

    cur.close()
    db_pool.putconn(conn)


def get_chapters(novel_url):
    novel_url = novel_url.strip()
    if is_meionovels(novel_url):
        # Use the full catalogue in default reading order, even for a search or sort URL.
        series_url = urlsplit(novel_url)._replace(query="", fragment="").geturl()
        response = source_response(series_url)
        return meionovels_series(response.text, str(response.url))
    if is_sakuranovel(novel_url):
        response = source_response(novel_url)
        return sakuranovel_series(response.text, str(response.url))
    
    # --- Strategy 1: curl_cffi with TLS browser impersonation + retries ---
    max_cffi_retries = 4
    base_delay = 3.0
    
    for attempt in range(max_cffi_retries):
        try:
            if attempt == 0:
                print(f"[get_chapters] Trying curl_cffi (impersonate={CFFI_IMPERSONATE})...")
            else:
                print(f"[get_chapters] curl_cffi retry {attempt+1}/{max_cffi_retries}...")
            
            # On first attempt or after Cloudflare block, warm up the session
            # by visiting the site homepage to collect cookies
            if attempt > 0 or not cffi_session.cookies:
                try:
                    domain = '/'.join(novel_url.split('/')[:3])  # e.g. https://meionovels.com
                    warm_r = cffi_get(domain + '/', timeout=15)
                    if warm_r.status_code == 200:
                        print(f"  [CFFI] Session warmed up (homepage {warm_r.status_code}, cookies: {len(cffi_session.cookies)})")
                    time.sleep(random.uniform(1.0, 2.5))
                except CloudflareChallenge:
                    raise
                except Exception:
                    pass
            
            r_main = cffi_get(novel_url, timeout=30)
            
            if r_main.status_code == 200:
                canonical_url = str(r_main.url)
                html_text = r_main.text
                
                # Title extraction
                title = None
                m_title = re.search(r'<div[^>]*class=["\'][^"\']*post-title[^"\']*["\'][^>]*>[\s\S]*?<h[13][^>]*>([\s\S]*?)</h[13]>', html_text)
                if m_title:
                    title = html_unescape(re.sub(r'<[^>]+>', '', m_title.group(1)).strip())
                if not title:
                    m_head = re.search(r'<title>([^<]+)</title>', html_text)
                    if m_head:
                        title = html_unescape(m_head.group(1).split('-')[0].strip())
                if not title or title == "Just a moment...":
                    title = canonical_url.rstrip('/').split('/')[-1].replace('-', ' ').title()

                # Cover extraction
                cover_url = None
                m_cover = re.search(r'<div[^>]*class=["\'][^"\']*summary_image[^"\']*["\'][^>]*>[\s\S]*?<img[^>]+(?:data-src|data-lazy-src|src)=["\']([^"\']+)["\']', html_text)
                if m_cover:
                    cover_url = m_cover.group(1)

                # Fetch chapters via Madara AJAX endpoint on CANONICAL URL
                ajax_url = canonical_url.rstrip('/') + '/ajax/chapters/'
                r_ch = cffi_post(ajax_url, headers={'X-Requested-With': 'XMLHttpRequest'}, timeout=20)
                ch_html = r_ch.text if (r_ch.status_code == 200 and len(r_ch.text) > 50) else html_text
                
                pattern = r'<li[^>]*class="[^"]*wp-manga-chapter[^"]*"[^>]*>[\s\S]*?<a[^>]+href=["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>'
                matches = re.findall(pattern, ch_html)

                if not matches:
                    matches = re.findall(r'<a[^>]+href=["\'](https?://[^"\']*/(volume|chapter)[^"\']*)["\'][^>]*>([\s\S]*?)</a>', ch_html, re.IGNORECASE)
                    # Fix: re.findall with 3 groups returns 3-tuples, extract href and title
                    if matches and len(matches[0]) == 3:
                        matches = [(m[0], m[2]) for m in matches]

                if matches:
                    links = []
                    seen_urls = set()
                    for href, raw_t in matches:
                        clean_t = html_unescape(re.sub(r'<[^>]+>', '', raw_t).strip())
                        if href not in seen_urls and clean_t:
                            seen_urls.add(href)
                            links.append({'title': clean_t, 'url': href})
                    
                    if links:
                        # In Madara /ajax/chapters/, newest is on top, so reverse to oldest first
                        links.reverse()
                        print(f"[CFFI] Found {len(links)} chapters for: {title}")
                        return title, cover_url, None, links
                
                # Got 200 but no chapters found — page might be incomplete
                print(f"  [CFFI] Got 200 but no chapters found in HTML (attempt {attempt+1})")
            else:
                status = r_main.status_code
                print(f"  [CFFI] Novel page failed: HTTP {status} (attempt {attempt+1})")

            # Backoff before retry
            if attempt < max_cffi_retries - 1:
                backoff = base_delay * (2 ** attempt) + random.uniform(2, 5)
                print(f"  [CFFI] Backing off {backoff:.1f}s before retry...")
                time.sleep(backoff)
                
        except CloudflareChallenge:
            raise
        except Exception as e:
            print(f"  [CFFI] get_chapters error: {type(e).__name__}: {e} (attempt {attempt+1})")
            if attempt < max_cffi_retries - 1:
                backoff = base_delay * (2 ** attempt) + random.uniform(2, 5)
                time.sleep(backoff)

    # Try rendering the series if the HTTP response did not yield chapters.
    if ANTIBROW_AVAILABLE:
        print("[get_chapters] Falling back to antibrow (anti-detect browser)...")
        
        try:
            html, page = _antibrow_get_page_html(novel_url, wait_for_selector='.post-title')
            
            if page is not None and html:
                try:
                    # Run the same extraction via Playwright JS in the real browser
                    script = """
                        async () => {
                            // 1. Title
                            let title = '';
                            const titleEl = document.querySelector('.post-title h1, .post-title h3, h1');
                            if (titleEl && titleEl.innerText.trim()) {
                                title = titleEl.innerText.trim();
                            } else {
                                title = document.title.split('-')[0].trim();
                            }

                            // 2. Cover (and fetch as base64)
                            let cover_url = null;
                            let cover_base64 = null;
                            const img = document.querySelector('.summary_image img');
                            if (img) {
                                cover_url = img.dataset.src || img.dataset.lazySrc || img.src;
                                if (cover_url) {
                                    try {
                                        let resp = await fetch(cover_url);
                                        let blob = await resp.blob();
                                        cover_base64 = await new Promise((resolve, reject) => {
                                            let reader = new FileReader();
                                            reader.onloadend = () => resolve(reader.result);
                                            reader.onerror = reject;
                                            reader.readAsDataURL(blob);
                                        });
                                    } catch(e) {
                                        console.error('Failed to fetch cover image:', e);
                                    }
                                }
                            }

                            // 3. Chapters via in-browser AJAX fetch
                            let chapters = [];
                            try {
                                let ajaxUrl = window.location.href.replace(/\\/?$/, '/ajax/chapters/');
                                let resp = await fetch(ajaxUrl, {
                                    method: 'POST',
                                    headers: { 'X-Requested-With': 'XMLHttpRequest' }
                                });
                                if (resp.headers.get('cf-mitigated') === 'challenge') return {challengeUrl: ajaxUrl};
                                if (resp.status === 200) {
                                    let html = await resp.text();
                                    let parser = new DOMParser();
                                    let doc = parser.parseFromString(html, 'text/html');
                                    let seen = new Set();
                                    doc.querySelectorAll('.wp-manga-chapter a').forEach(a => {
                                        let h = a.href;
                                        let t = a.innerText.trim();
                                        if (h && t && !seen.has(h)) {
                                            seen.add(h);
                                            chapters.push({ title: t, url: h });
                                        }
                                    });
                                    if (chapters.length > 0) {
                                        chapters.reverse();
                                    }
                                }
                            } catch(e) {}

                            // 4. Fallback: inspect DOM directly if chapters are already present in page
                            if (chapters.length === 0) {
                                let seen = new Set();
                                document.querySelectorAll('.wp-manga-chapter a').forEach(a => {
                                    let h = a.href;
                                    let t = a.innerText.trim();
                                    if (h && t && !seen.has(h)) {
                                        seen.add(h);
                                        chapters.push({ title: t, url: h });
                                    }
                                });
                                if (chapters.length > 0) {
                                    chapters.reverse();
                                }
                            }

                            return {
                                title: title,
                                cover_url: cover_url,
                                cover_base64: cover_base64,
                                chapters: chapters,
                                debug: {
                                    pageTitle: document.title,
                                    url: window.location.href,
                                    hasPostTitle: !!document.querySelector('.post-title'),
                                    hasMangaChapter: document.querySelectorAll('.wp-manga-chapter').length,
                                    totalLinks: document.querySelectorAll('a').length,
                                    bodyLength: document.body.innerHTML.length
                                }
                            };
                        }
                    """
                    extracted = page.evaluate(script)
                    if extracted and extracted.get("challengeUrl"):
                        raise CloudflareChallenge(f"Cloudflare challenge at {extracted['challengeUrl']}")
                    
                    if not extracted:
                        raise Exception("Failed to execute extraction script in browser")
                    
                    title = extracted.get('title') or "Unknown Title"
                    cover_url = extracted.get('cover_url')
                    cover_base64 = extracted.get('cover_base64')
                    links = extracted.get('chapters') or []
                    debug = extracted.get('debug', {})

                    if not links:
                        print(f"  [antibrow] Debug info: {debug}")
                        raise Exception(f"No chapters found for {novel_url}. Is the selector correct?")
                        
                    print(f"[antibrow] Successfully extracted {len(links)} chapters for: {title}")
                    return title, cover_url, cover_base64, links
                    
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass
            else:
                raise Exception("antibrow failed to load page")
                
        except CloudflareChallenge:
            raise
        except Exception as e:
            print(f"  [antibrow] get_chapters error: {e}")
    
    # --- Strategy 3: DrissionPage (legacy fallback) ---
    print("[get_chapters] Falling back to DrissionPage (local Chromium)...")
    
    try:
        from DrissionPage import ChromiumPage, ChromiumOptions
    except ImportError:
        raise Exception("All scraping strategies failed. DrissionPage not installed. Please run: pip install DrissionPage")

    # Set up DrissionPage options
    co = ChromiumOptions()
    if HEADLESS:
        co.headless()
    
    co.set_argument('--no-sandbox')
    co.set_argument('--disable-gpu')
    co.set_argument('--disable-setuid-sandbox')
    co.set_argument('--disable-blink-features=AutomationControlled')
    
    page = ChromiumPage(co)
    
    try:
        print(f"Navigating to novel page...")
        page.get(novel_url, retry=2, interval=3)
        
        check_challenge(novel_url, None, page.html)

        # Run extraction JS script (must use return keyword for DrissionPage run_js)
        script = """
            return (function() {
                // 1. Title
                var title = '';
                var titleEl = document.querySelector('.post-title h1, .post-title h3, h1');
                if (titleEl && titleEl.innerText.trim()) {
                    title = titleEl.innerText.trim();
                } else {
                    title = document.title.split('-')[0].trim();
                }

                // 2. Cover URL (no base64 in sync mode)
                var cover_url = null;
                var img = document.querySelector('.summary_image img');
                if (img) {
                    cover_url = img.dataset.src || img.dataset.lazySrc || img.src;
                }

                // 3. Chapters via sync XMLHttpRequest
                var chapters = [];
                try {
                    var ajaxUrl = window.location.href.replace(/\\/?$/, '/ajax/chapters/');
                    var xhr = new XMLHttpRequest();
                    xhr.open('POST', ajaxUrl, false);
                    xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
                    xhr.send();
                    if (xhr.getResponseHeader('cf-mitigated') === 'challenge') return {challengeUrl: ajaxUrl};
                    if (xhr.status === 200) {
                        var parser = new DOMParser();
                        var doc = parser.parseFromString(xhr.responseText, 'text/html');
                        var seen = new Set();
                        doc.querySelectorAll('.wp-manga-chapter a').forEach(function(a) {
                            var h = a.href;
                            var t = a.innerText.trim();
                            if (h && t && !seen.has(h)) {
                                seen.add(h);
                                chapters.push({ title: t, url: h });
                            }
                        });
                        if (chapters.length > 0) {
                            chapters.reverse();
                        }
                    }
                } catch(e) {}

                // 4. Fallback: inspect DOM directly
                if (chapters.length === 0) {
                    var seen2 = new Set();
                    document.querySelectorAll('.wp-manga-chapter a').forEach(function(a) {
                        var h = a.href;
                        var t = a.innerText.trim();
                        if (h && t && !seen2.has(h)) {
                            seen2.add(h);
                            chapters.push({ title: t, url: h });
                        }
                    });
                    if (chapters.length > 0) {
                        chapters.reverse();
                    }
                }

                return {
                    title: title,
                    cover_url: cover_url,
                    cover_base64: null,
                    chapters: chapters,
                    debug: {
                        pageTitle: document.title,
                        url: window.location.href,
                        hasPostTitle: !!document.querySelector('.post-title'),
                        hasMangaChapter: document.querySelectorAll('.wp-manga-chapter').length,
                        totalLinks: document.querySelectorAll('a').length,
                        bodyLength: document.body.innerHTML.length
                    }
                };
            })()
        """
        extracted = page.run_js(script)
        if extracted and extracted.get("challengeUrl"):
            raise CloudflareChallenge(f"Cloudflare challenge at {extracted['challengeUrl']}")
        
        if not extracted:
            raise Exception("Failed to execute extraction script in browser")
            
        title = extracted.get('title') or "Unknown Title"
        cover_url = extracted.get('cover_url')
        cover_base64 = extracted.get('cover_base64')
        links = extracted.get('chapters') or []
        debug = extracted.get('debug', {})

        if not links:
            print(f"  [DrissionPage] Debug info: {debug}")
            raise Exception(f"No chapters found for {novel_url}. Is the selector correct?")
            
        print(f"[DrissionPage] Successfully extracted {len(links)} chapters for: {title}")
        return title, cover_url, cover_base64, links
        
    finally:
        try:
            page.quit()
        except:
            pass


def get_or_create_novel(cur, title, url, cover_url):
    cur.execute(
        "INSERT INTO public.novels(title, url, cover_url) VALUES(%s, %s, %s) ON CONFLICT (url) DO UPDATE SET cover_url = EXCLUDED.cover_url RETURNING id",
        (title, url, cover_url)
    )
    res = cur.fetchone()
    if res:
        return res[0]
    
    cur.execute("SELECT id FROM public.novels WHERE url = %s", (url,))
    return cur.fetchone()[0]



def run(target_url=None):
    if not target_url:
        target_url = NOVEL_URL
        
    if not target_url or target_url in ("ALL_FORCE", "ALL"):
        is_force = (target_url == "ALL_FORCE")
        mode_str = "Full re-scrape (overwrite)" if is_force else "Smart sync (fill missing & new chapters)"
        # If no specific URL provided or 'ALL'/'ALL_FORCE', scrape all existing novels
        conn = db_pool.getconn()
        cur = conn.cursor()
        cur.execute("SELECT url FROM public.novels")
        urls = [row[0] for row in cur.fetchall()]
        cur.close()
        db_pool.putconn(conn)
        
        print(f"Found {len(urls)} novels to process. Mode: {mode_str}")
        if not urls:
            raise RuntimeError("No novels to scrape")
        failures = 0
        for u in urls:
            try:
                print(f"\n--- Processing: {u} ---")
                run_single_novel(u, force=is_force)
            except Exception as e:
                failures += 1
                print(f"FAILED NOVEL {u}: {e}")
        if failures:
            raise RuntimeError(f"{failures} of {len(urls)} novels failed")
    else:
        is_force = target_url.startswith("FORCE:")
        clean_url = target_url.replace("FORCE:", "").strip()
        mode_str = "force overwrite" if is_force else "smart sync (fill missing/new)"
        print(f"Scraping single novel: {clean_url} [{mode_str}]")
        run_single_novel(clean_url, force=is_force)
    


def run_single_novel(novel_url, force=False):
    title, cover_url, cover_base64, chapters = get_chapters(novel_url)
    if not chapters:
        raise ValueError(f"Empty chapter list at {novel_url}")
    print(f"Found novel: {title} with {len(chapters)} chapters. Cover: {cover_url}")

    conn = db_pool.getconn()
    cur = conn.cursor()

    novel_id = get_or_create_novel(cur, title, novel_url, cover_url)

    # If we successfully grabbed the cover as base64, upload it to storage!
    if cover_base64 and storage.enabled:
        try:
            import base64
            # format: data:image/jpeg;base64,...
            header, encoded = cover_base64.split(",", 1)
            content_type = header.split(";")[0].split(":")[1]
            cover_bytes = base64.b64decode(encoded)
            
            new_cover_url = storage.upload_cover(novel_id, cover_bytes, content_type)
            if new_cover_url:
                print(f"Successfully re-hosted cover image to Supabase: {new_cover_url}")
                # Update database with new URL
                cur.execute("UPDATE public.novels SET cover_url = %s WHERE id = %s", (new_cover_url, novel_id))
                conn.commit()
        except Exception as e:
            print(f"Failed to process and upload cover base64: {e}")
    
    # 1. Register all chapters upfront so DB and Admin UI immediately reflect the true chapter count (e.g. 110)
    cur.executemany(
        """
        INSERT INTO public.chapters (novel_id, title, chapter_index, is_scraped)
        VALUES (%s, %s, %s, false)
        ON CONFLICT (novel_id, chapter_index) DO UPDATE
        SET title = EXCLUDED.title
        """,
        [(novel_id, ch["title"], i + 1) for i, ch in enumerate(chapters)]
    )
    conn.commit()

    if force:
        print(f"FORCING RE-SCRAPE: Overwriting contents for novel {title}.")
        completed_indices = set()
    else:
        # Check which chapters already have content in DB or Storage
        cur.execute("""
            SELECT chapter_index FROM public.chapters 
            WHERE novel_id = %s 
              AND (is_scraped = true OR EXISTS (SELECT 1 FROM public.contents cont WHERE cont.chapter_id = chapters.id LIMIT 1))
        """, (novel_id,))
        completed_indices = set(row[0] for row in cur.fetchall())
        
    print(f"Completed chapters: {len(completed_indices)} / {len(chapters)}")

    cur.close()
    db_pool.putconn(conn)

    q = queue.Queue()
    tasks_added = 0

    for i, ch in enumerate(chapters):
        chapter_idx = i + 1
        if chapter_idx not in completed_indices:
            q.put((chapter_idx, ch))
            tasks_added += 1

    if tasks_added == 0:
        print("No new chapters to scrape. Novel is up to date.")
        return

    # Reset stats for this novel
    with stats_lock:
        stats['scraped'] = 0
        stats['storage_saved'] = 0
        stats['db_saved'] = 0
        stats['failed'] = 0

    print(f"Adding {tasks_added} new chapters to the queue.")

    insert_queue = queue.Queue()
    challenged = threading.Event()
    with ThreadPoolExecutor(max_workers=WORKERS + 1) as executor:
        writer = executor.submit(db_writer, insert_queue)
        workers = [executor.submit(worker, q, novel_id, insert_queue, challenged) for _ in range(WORKERS)]
        wait(workers)
        insert_queue.put(None)
        writer.result()
        for future in workers:
            future.result()

    # Print summary
    with stats_lock:
        print(f"\n===== Summary for {title} =====")
        print(f"  Scraped:  {stats['scraped']}")
        print(f"  Storage:  {stats['storage_saved']}")
        print(f"  Database: {stats['db_saved']}")
        print(f"  Failed:   {stats['failed']}")
    if stats['failed'] or stats['scraped'] != tasks_added:
        raise RuntimeError(f"{title}: saved {stats['scraped']} of {tasks_added} requested chapters")
    print(f"DONE for {title}\n")


if __name__ == "__main__":
    try:
        run()
    finally:
        _close_antibrow_browser()
