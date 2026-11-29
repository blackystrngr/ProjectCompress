"""
features/web_crawler.py

Concurrent, robots-aware recursive domain crawler.

Features:
  • Worker pool (1–32 concurrent fetchers)
  • Robots.txt respect (opt-out)
  • Sitemap.xml seeding (opt-out)
  • Optional JS rendering via Playwright (worker cap 4)
  • curl_cffi TLS impersonation when available
  • Cookie persistence from cookies.txt
  • Per-host rate limiting
  • Retry with exponential backoff
  • IPv4-only IP extraction (public by default; CSS/JS/version noise filtered)
  • Live activity feed: URLs being crawled + dirsearch-style request log
  • Results persisted to disk while crawling; UI reattaches after reload
  • Bounded URL memory (max_seen cap)
  • SSE streaming + proper cancel finalization
  • Scope: exact host or base domain (all subdomains)
"""

import os
import re
import json
import time
import uuid
import queue
import random
import ipaddress
import logging
import threading
from urllib.parse import urljoin, urlparse, urlunparse, urldefrag
from urllib.robotparser import RobotFileParser
from collections import defaultdict, deque

import requests
from bs4 import BeautifulSoup
from flask import request, jsonify, send_file, Response, stream_with_context, abort

from tasks import save_task, load_task, get_all_task_ids
from config import UPLOAD_FOLDER, PROXY_DICT

logger = logging.getLogger(__name__)

# ─── Optional dependencies ───────────────────────────────────────
try:
    from curl_cffi import requests as curl_requests
    CURL_CFFI = True
except ImportError:
    CURL_CFFI = False
    logger.info("curl_cffi not installed — using stock requests (slower on Cloudflare)")

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT = True
except ImportError:
    PLAYWRIGHT = False

try:
    from config import COOKIES_FILE as _CF
    COOKIES_FILE = _CF or ''
except Exception:
    COOKIES_FILE = ''


# ─── Constants ───────────────────────────────────────────────────
DEFAULT_WORKERS = 4
MAX_WORKERS = 32
JS_MAX_WORKERS = 4          # each worker opens its own Chromium
DEFAULT_TIMEOUT = 20
DEFAULT_DELAY_MS = 0
DEFAULT_MAX_SEEN = 100_000
IDLE_THRESHOLD_SEC = 8.0    # quiescence window before finalizing

DEFAULT_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
              'AppleWebKit/537.36 (KHTML, like Gecko) '
              'Chrome/120.0.0.0 Safari/537.36')

UA_POOL = [
    DEFAULT_UA,
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) '
    'Gecko/20100101 Firefox/122.0',
]

SKIP_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.gif', '.svg', '.ico', '.webp', '.bmp',
    '.mp4', '.webm', '.mkv', '.avi', '.mov', '.flv',
    '.mp3', '.wav', '.flac', '.aac', '.ogg',
    '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.zip', '.gz', '.rar', '.7z',
    '.ttf', '.woff', '.woff2', '.eot',
    '.js', '.css', '.xml', '.json', '.php', '.asp', '.aspx', '.jsp',
    '.do', '.action', '.cgi', '.pl', '.py', '.rb', '.go', '.java',
    '.class', '.jar', '.war', '.ear',
    '.rss', '.atom', '.feed', '.conf', '.cfg', '.ini', '.yaml', '.yml',
    '.toml', '.htaccess', '.htpasswd', '.sql', '.db', '.sqlite',
    '.log', '.tmp', '.bak', '.exe', '.dll', '.so', '.dylib',
    '.pem', '.key', '.crt', '.csr',
}

# Strict IPv4: not glued to word chars / dots / dashes / colons, so version
# strings (jquery-3.6.0.1.min.js), IPv6 fragments and hashes don't match.
IPV4_RE = re.compile(
    r'(?<![\w.\-:])'
    r'(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}'
    r'(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)'
    r'(?![\w\-]|\.\w)'
)
_SCRIPT_BODY_RE = re.compile(r'(<script\b[^>]*>).*?</script\s*>', re.I | re.S)
_STYLE_RE = re.compile(r'<style\b[^>]*>.*?</style\s*>', re.I | re.S)


# ─── URL / domain helpers ────────────────────────────────────────
def _canonicalize(url, base):
    """Resolve against base, strip fragment, lowercase scheme/host."""
    if not url or not isinstance(url, str):
        return None
    url = url.strip().rstrip('.,;:!?)]}')
    try:
        if url.startswith('//'):
            url = 'https:' + url
        resolved = urljoin(base, url)
        parsed = urlparse(resolved)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            return None
        resolved, _ = urldefrag(resolved)
        return urlunparse((
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path or '/',
            parsed.params,
            parsed.query,
            '',
        ))
    except Exception:
        return None


def _clean_domain(host):
    if not host:
        return None
    host = host.lower()
    if ':' in host:
        host = host.split(':')[0]
    if host.startswith('www.'):
        host = host[4:]
    host = host.rstrip('.')
    return host if _is_valid_domain(host) else None


def _is_valid_domain(domain):
    if not domain or not isinstance(domain, str):
        return False
    domain = domain.lower().strip()
    if '.' not in domain:
        return False
    if re.match(r'^\d+\.\d+\.\d+\.\d+$', domain):
        return False
    if any(c in domain for c in '/?=&%#;:@'):
        return False
    for ext in SKIP_EXTENSIONS:
        if domain.endswith(ext):
            return False
    pattern = re.compile(
        r'^([a-z0-9]([a-z0-9-]*[a-z0-9])?)\.([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)*[a-z]{2,}$'
    )
    if not pattern.match(domain):
        return False
    parts = domain.split('.')
    if len(parts) < 2 or len(parts[0]) < 2:
        return False
    if domain in ('localhost', 'local', 'internal', 'intranet', 'router', 'gateway'):
        return False
    return True


def _extract_domain(url):
    try:
        return _clean_domain(urlparse(url).netloc.lower())
    except Exception:
        return None


def _same_scope(url, target_domain, scope):
    """True if URL is within crawl scope (exact host or base-domain subtree)."""
    try:
        h = urlparse(url).netloc.lower().split(':')[0]
        if h.startswith('www.'):
            h = h[4:]
        target = target_domain[4:] if target_domain.startswith('www.') else target_domain
        if scope == 'exact':
            return h == target
        return h == target or h.endswith('.' + target)
    except Exception:
        return False


def _extract_ips(html, include_private=False):
    """IPv4 only. Script bodies / <style> are ignored (version-string noise);
    script src= and every attribute are still scanned."""
    text = _STYLE_RE.sub(' ', _SCRIPT_BODY_RE.sub(r'\1', html))
    out = set()
    for m in IPV4_RE.finditer(text):
        try:
            ip = ipaddress.IPv4Address(m.group(0))
        except ValueError:
            continue
        if (ip.is_loopback or ip.is_multicast or ip.is_unspecified
                or ip.is_link_local):
            continue
        if not include_private and not ip.is_global:
            continue
        out.add(str(ip))
    return out


# ─── Session factory ─────────────────────────────────────────────
def _make_session(worker_id=0, use_impersonate=True):
    """Build a session with cookies, proxy, UA, and TLS fingerprint."""
    if CURL_CFFI and use_impersonate:
        try:
            s = curl_requests.Session(impersonate='chrome120')
        except Exception:
            try:
                s = curl_requests.Session(impersonate='chrome')
            except Exception:
                s = requests.Session()
    else:
        s = requests.Session()

    if PROXY_DICT:
        try:
            s.proxies.update(PROXY_DICT)
        except Exception:
            pass

    if not CURL_CFFI:
        s.headers.update({
            'User-Agent': UA_POOL[worker_id % len(UA_POOL)],
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
            'Accept-Encoding': 'gzip, deflate, br',
            'Connection': 'keep-alive',
        })

    _apply_cookies(s)
    return s


def _apply_cookies(session):
    if not COOKIES_FILE or not os.path.exists(COOKIES_FILE):
        return
    try:
        with open(COOKIES_FILE, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = line.split('\t')
                if len(parts) >= 7:
                    dom, _, pth, _, _, name, val = parts[:7]
                    try:
                        session.cookies.set(
                            name, val,
                            domain=dom.lstrip('.'),
                            path=pth or '/',
                        )
                    except Exception:
                        pass
    except Exception as e:
        logger.debug(f"cookie load failed: {e}")


# ─── HTML extraction ────────────────────────────────────────────
def _extract_urls_from_html(html, base):
    """Extract every plausible URL from tags, JS, meta, and raw text."""
    urls = set()

    if not html:
        return urls

    soup = None
    try:
        soup = BeautifulSoup(html, 'html.parser')
    except Exception:
        pass

    if soup:
        tag_attrs = [
            ('a', 'href'), ('link', 'href'), ('script', 'src'),
            ('img', 'src'), ('iframe', 'src'), ('source', 'src'),
            ('video', 'src'), ('audio', 'src'), ('embed', 'src'),
            ('object', 'data'), ('form', 'action'),
        ]
        for tag_name, attr in tag_attrs:
            for tag in soup.find_all(tag_name):
                v = tag.get(attr)
                if v:
                    u = _canonicalize(v, base)
                    if u:
                        urls.add(u)

        # srcset
        for tag in soup.find_all(['img', 'source']):
            srcset = tag.get('srcset')
            if srcset:
                for part in srcset.split(','):
                    p = part.strip().split(' ')[0]
                    if p:
                        u = _canonicalize(p, base)
                        if u:
                            urls.add(u)

        # data-* attributes
        for tag in soup.find_all():
            for a in tag.attrs:
                if a.startswith('data-') and ('src' in a or 'url' in a or 'href' in a):
                    v = tag.get(a)
                    if v and isinstance(v, str):
                        u = _canonicalize(v, base)
                        if u:
                            urls.add(u)

        # <base>
        base_tag = soup.find('base')
        if base_tag and base_tag.get('href'):
            u = _canonicalize(base_tag['href'], base)
            if u:
                urls.add(u)

        # <meta og:url / twitter:url>
        for meta in soup.find_all('meta'):
            c = meta.get('content')
            prop = (meta.get('property') or meta.get('name') or '').lower()
            if c and prop in ('og:url', 'twitter:url'):
                u = _canonicalize(c, base)
                if u:
                    urls.add(u)

        # inline <script> URLs
        for script in soup.find_all('script'):
            if script.string:
                for m in re.finditer(
                    r'[\'"](https?://[^\'"\s<>]{4,}?)[\'"]',
                    script.string,
                ):
                    u = _canonicalize(m.group(1), base)
                    if u:
                        urls.add(u)

    # Raw regex scan of the full HTML (catches URLs in JSON blobs etc.)
    for m in re.finditer(r'https?://[^\s\'"<>\\]+', html):
        u = _canonicalize(m.group(0), base)
        if u:
            urls.add(u)

    return urls


# ─── Robots.txt & sitemap ───────────────────────────────────────
def _fetch_robots(session, base_url, timeout):
    rp = RobotFileParser()
    try:
        parsed = urlparse(base_url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        resp = session.get(robots_url, timeout=timeout, allow_redirects=True)
        if resp.status_code == 200:
            rp.parse(resp.text.splitlines())
            return rp
    except Exception as e:
        logger.debug(f"robots.txt fetch failed: {e}")
    rp.allow_all = True
    return rp


def _fetch_sitemap_urls(session, base_url, timeout, max_items=5000):
    """Try /sitemap.xml + any Sitemap: entries from robots.txt."""
    parsed = urlparse(base_url)
    sitemaps = [f"{parsed.scheme}://{parsed.netloc}/sitemap.xml"]

    try:
        resp = session.get(
            f"{parsed.scheme}://{parsed.netloc}/robots.txt", timeout=timeout,
        )
        if resp.status_code == 200:
            for line in resp.text.splitlines():
                if line.lower().startswith('sitemap:'):
                    sm = line.split(':', 1)[1].strip()
                    if sm:
                        sitemaps.append(sm)
    except Exception:
        pass

    urls = set()
    visited = set()
    queue_sm = list(sitemaps)

    while queue_sm and len(urls) < max_items:
        sm = queue_sm.pop(0)
        if sm in visited:
            continue
        visited.add(sm)
        try:
            resp = session.get(sm, timeout=timeout)
            if resp.status_code != 200:
                continue
            text = resp.text
            for m in re.finditer(r'<loc>\s*([^<\s]+)\s*</loc>', text):
                loc = m.group(1).strip()
                if loc.endswith(('.xml', '.xml.gz')):
                    if loc not in visited and len(queue_sm) < 20:
                        queue_sm.append(loc)
                else:
                    u = _canonicalize(loc, base_url)
                    if u:
                        urls.add(u)
                        if len(urls) >= max_items:
                            break
        except Exception as e:
            logger.debug(f"sitemap {sm} failed: {e}")

    return urls


# ─── Fetching (with retries + optional JS) ──────────────────────
_tl = threading.local()  # thread-local Playwright state


def _fetch_js(url, timeout, worker_id):
    """→ (html, final_url, status, note)"""
    if not PLAYWRIGHT:
        return None, None, None, 'playwright missing'
    try:
        if not hasattr(_tl, 'pw'):
            _tl.pw = sync_playwright().start()
            _tl.browser = _tl.pw.chromium.launch(
                headless=True,
                args=[
                    '--no-sandbox', '--disable-dev-shm-usage',
                    '--disable-blink-features=AutomationControlled',
                ],
            )
            _tl.context = _tl.browser.new_context(
                user_agent=UA_POOL[worker_id % len(UA_POOL)],
                viewport={'width': 1280, 'height': 720},
            )
        page = _tl.context.new_page()
        try:
            resp = page.goto(url, timeout=timeout * 1000, wait_until='domcontentloaded')
            page.wait_for_timeout(1200)
            return page.content(), page.url, (resp.status if resp else None), ''
        finally:
            try:
                page.close()
            except Exception:
                pass
    except Exception as e:
        logger.debug(f"JS fetch failed {url}: {e}")
        return None, None, None, str(e).split('\n')[0][:60]


def _fetch_with_retries(ctx, session, url, worker_id):
    """→ (html, final_url, status, note). html is None on failure/non-HTML."""
    retries = ctx.cfg['retries']
    timeout = ctx.cfg['timeout']
    use_js = ctx.cfg['render_js']

    for attempt in range(retries + 1):
        if ctx.stop_event.is_set():
            return None, None, None, 'stopped'
        try:
            if use_js:
                return _fetch_js(url, timeout, worker_id)
            resp = session.get(url, timeout=timeout, allow_redirects=True)
            ct = (resp.headers.get('content-type') or '').lower()
            if not any(x in ct for x in ('html', 'xml', 'text/plain')):
                return None, resp.url, resp.status_code, 'non-html'
            return resp.text, resp.url, resp.status_code, ''
        except Exception as e:
            if attempt < retries:
                time.sleep(1.5 ** attempt)
                continue
            logger.debug(f"fetch failed {url}: {e}")
            return None, None, None, type(e).__name__ + ': ' + str(e).split('\n')[0][:40]
    return None, None, None, 'error'


# ─── Per-task state ──────────────────────────────────────────────
LOG_MAX = 300                 # request-log entries kept per crawl (memory)
RESULT_SUFFIXES = ('_domains.txt', '_ips.txt')

# Binary / static assets are never fetched (their *hosts* are still harvested).
# Page-script extensions (.php .asp .aspx .jsp …) are deliberately NOT here.
STATIC_EXT = {
    '.jpg', '.jpeg', '.png', '.gif', '.svg', '.ico', '.webp', '.bmp', '.avif',
    '.mp4', '.webm', '.mkv', '.avi', '.mov', '.flv', '.m4v',
    '.mp3', '.wav', '.flac', '.aac', '.ogg', '.m4a',
    '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
    '.zip', '.gz', '.rar', '.7z', '.tar', '.tgz', '.iso', '.dmg', '.apk',
    '.ttf', '.woff', '.woff2', '.eot', '.otf',
    '.js', '.mjs', '.css', '.map', '.json',
    '.exe', '.dll', '.so', '.msi', '.bin',
}

_contexts = {}                # task_id -> live CrawlContext
_contexts_lock = threading.Lock()


def _is_crawlable(url):
    path = urlparse(url).path.lower()
    dot = path.rfind('.')
    if dot == -1 or '/' in path[dot:]:
        return True
    return path[dot:] not in STATIC_EXT


class CrawlContext:
    def __init__(self, task_id, cfg):
        self.task_id = task_id
        self.cfg = cfg
        self.start_url = cfg['start_url']
        self.target_domain = _extract_domain(self.start_url)

        self.stop_event = threading.Event()
        self.frontier = queue.Queue()
        self.work_available = threading.Semaphore(0)

        self.seen = set()
        self.seen_lock = threading.Lock()

        self.domains = set()
        self.domains_lock = threading.Lock()

        self.ips = set()
        self.ips_lock = threading.Lock()

        self.pending = 0
        self.pending_lock = threading.Lock()

        self.stats = {
            'pages_visited': 0,
            'pages_failed': 0,
            'urls_found': 0,
            'workers_active': 0,
        }
        self.stats_lock = threading.Lock()

        self.host_last_hit = defaultdict(float)
        self.host_lock = threading.Lock()

        self.robots = None
        self.started_at = time.time()

        self.include_private = cfg['include_private']

        # Live activity (what each worker is on + dirsearch-style log)
        self.log_lock = threading.Lock()
        self.current = {}                       # worker_id -> {url, depth, t0}
        self.recent = deque(maxlen=LOG_MAX)
        self.log_seq = 0

        # Result files (rewritten atomically whenever the sets change)
        self.output_file = cfg['output_file']
        self.ips_file = cfg['ips_file']
        self.output_path = os.path.join(UPLOAD_FOLDER, self.output_file)
        self.ips_path = os.path.join(UPLOAD_FOLDER, self.ips_file)
        self.file_lock = threading.Lock()
        self.last_saved = (-1, -1)


# ─── Result files ───────────────────────────────────────────────
def _dom_key(d):
    # sktelecom.com, careers.sktelecom.com, news.sktelecom.com …
    return d.split('.')[::-1]


def _ip_key(s):
    return tuple(int(x) for x in s.split('.'))


def _atomic_write(path, lines):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        for line in lines:
            f.write(line + '\n')
    os.replace(tmp, path)


def _write_results(ctx, force=False):
    """Persist current domains/IPs to disk (only when they changed)."""
    with ctx.domains_lock:
        doms = sorted(ctx.domains, key=_dom_key)
    with ctx.ips_lock:
        ips = sorted(ctx.ips, key=_ip_key)
    sig = (len(doms), len(ips))
    if not force and sig == ctx.last_saved:
        return
    try:
        with ctx.file_lock:
            _atomic_write(ctx.output_path, doms)
            _atomic_write(ctx.ips_path, ips)
        ctx.last_saved = sig
    except Exception as e:
        logger.warning(f"result write failed: {e}")


def _read_lines(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return [l.strip() for l in f if l.strip() and not l.startswith('#')]
    except OSError:
        return []


# ─── Activity log ───────────────────────────────────────────────
def _log(ctx, url, depth, status, size=0, links=0, ms=0, note=''):
    with ctx.log_lock:
        ctx.log_seq += 1
        ctx.recent.append({
            'n': ctx.log_seq,
            't': time.strftime('%H:%M:%S'),
            'url': url,
            'depth': depth,
            'status': status,
            'size': size,
            'links': links,
            'ms': ms,
            'note': note,
        })


def _progress(cfg, pages):
    if cfg.get('max_pages'):
        return min(99, int(100 * pages / cfg['max_pages']))
    return min(99, pages // 10)


def _update_task_state(ctx):
    t = load_task(ctx.task_id)
    if not t:
        return
    with ctx.stats_lock:
        stats = dict(ctx.stats)
    with ctx.domains_lock:
        domain_count = len(ctx.domains)
    with ctx.ips_lock:
        ip_count = len(ctx.ips)
    with ctx.pending_lock:
        pending = ctx.pending
    with ctx.log_lock:
        cur = next(iter(ctx.current.values()), None)

    t['progress'] = _progress(ctx.cfg, stats['pages_visited'])
    t['total_pages'] = stats['pages_visited']
    t['total_urls'] = stats['urls_found']
    t['failed_pages'] = stats['pages_failed']
    t['frontier'] = pending
    t['worker_count'] = stats['workers_active']
    t['domains_count'] = domain_count
    t['ips_count'] = ip_count
    t['current_url'] = cur['url'] if cur else None
    t['elapsed'] = int(time.time() - ctx.started_at)
    save_task(ctx.task_id, t)


# ─── Workers ────────────────────────────────────────────────────
def _process_url(ctx, worker_id, session, url, depth):
    # Per-host rate limit
    if ctx.cfg['delay_ms'] > 0:
        host = urlparse(url).netloc
        with ctx.host_lock:
            elapsed = time.time() - ctx.host_last_hit[host]
            wait = (ctx.cfg['delay_ms'] / 1000.0) - elapsed
            if wait > 0:
                time.sleep(wait)
            ctx.host_last_hit[host] = time.time()

    # Robots check
    if ctx.robots is not None and not ctx.robots.can_fetch('*', url):
        _log(ctx, url, depth, 'SKIP', note='robots.txt')
        return

    t1 = time.time()
    html, final_url, status, note = _fetch_with_retries(ctx, session, url, worker_id)
    ms = int((time.time() - t1) * 1000)

    if html is None:
        if note == 'non-html':
            _log(ctx, url, depth, status or 0, ms=ms, note='non-html')
            return
        with ctx.stats_lock:
            ctx.stats['pages_failed'] += 1
        _log(ctx, url, depth, status or 0, ms=ms, note=note or 'error')
        return

    # IPv4 only
    ips = _extract_ips(html, ctx.include_private)
    if ips:
        with ctx.ips_lock:
            ctx.ips |= ips

    # URLs / domains
    urls = _extract_urls_from_html(html, final_url)
    new_urls_count = 0

    for u in urls:
        with ctx.seen_lock:
            if u in ctx.seen:
                continue
            if len(ctx.seen) >= ctx.cfg['max_seen']:
                logger.warning(f"seen set reached max_seen={ctx.cfg['max_seen']}")
                break
            ctx.seen.add(u)
        new_urls_count += 1

        dom = _extract_domain(u)
        if dom and dom != ctx.target_domain:
            with ctx.domains_lock:
                ctx.domains.add(dom)

        if (depth < ctx.cfg['max_depth']
                and _same_scope(u, ctx.target_domain, ctx.cfg['scope'])
                and _is_crawlable(u)):
            with ctx.pending_lock:
                ctx.pending += 1
                ctx.frontier.put((u, depth + 1))
            ctx.work_available.release()

    with ctx.stats_lock:
        ctx.stats['urls_found'] += new_urls_count
        ctx.stats['pages_visited'] += 1

    _log(ctx, final_url or url, depth, status, size=len(html),
         links=new_urls_count, ms=ms)


def _worker(ctx, worker_id):
    session = _make_session(worker_id)
    with ctx.stats_lock:
        ctx.stats['workers_active'] += 1

    try:
        while not ctx.stop_event.is_set():
            if not ctx.work_available.acquire(timeout=2.0):
                continue
            try:
                url, depth = ctx.frontier.get_nowait()
            except queue.Empty:
                continue
            with ctx.log_lock:
                ctx.current[worker_id] = {'url': url, 'depth': depth,
                                          't0': time.time()}
            try:
                _process_url(ctx, worker_id, session, url, depth)
            except Exception as e:
                logger.debug(f"[w{worker_id}] error on {url}: {e}")
                with ctx.stats_lock:
                    ctx.stats['pages_failed'] += 1
                _log(ctx, url, depth, 0, note=str(e)[:60])
            finally:
                with ctx.log_lock:
                    ctx.current.pop(worker_id, None)
                with ctx.pending_lock:
                    ctx.pending -= 1
    finally:
        with ctx.stats_lock:
            ctx.stats['workers_active'] -= 1
        try:
            session.close()
        except Exception:
            pass


# ─── Monitor ────────────────────────────────────────────────────
def _monitor_until_done(ctx):
    last_pages = 0
    last_change = time.time()

    while not ctx.stop_event.is_set():
        try:
            t = load_task(ctx.task_id)
            if t and t.get('cancelled'):
                logger.info(f"Crawl {ctx.task_id} cancelled by user")
                ctx.stop_event.set()
                break

            with ctx.stats_lock:
                pages = ctx.stats['pages_visited']

            if ctx.cfg['max_pages'] and pages >= ctx.cfg['max_pages']:
                logger.info(f"Crawl {ctx.task_id} hit max_pages={ctx.cfg['max_pages']}")
                ctx.stop_event.set()
                break

            if pages != last_pages:
                last_pages = pages
                last_change = time.time()

            with ctx.pending_lock:
                pending = ctx.pending

            if pending == 0 and (time.time() - last_change) > IDLE_THRESHOLD_SEC:
                logger.info(f"Crawl {ctx.task_id} quiescent — finalizing")
                ctx.stop_event.set()
                break

            _update_task_state(ctx)
            _write_results(ctx)          # survives browser close / restart
        except Exception as e:
            logger.exception(f"monitor iteration error: {e}")

        time.sleep(1.0)


# ─── Finalize ───────────────────────────────────────────────────
def _finalize(ctx):
    try:
        _write_results(ctx, force=True)
        with ctx.domains_lock:
            n_dom = len(ctx.domains)
        with ctx.ips_lock:
            n_ip = len(ctx.ips)

        t = load_task(ctx.task_id)
        if t:
            t['status'] = 'cancelled' if t.get('cancelled') else 'done'
            t['progress'] = 100
            t['total_pages'] = ctx.stats.get('pages_visited', 0)
            t['total_urls'] = ctx.stats.get('urls_found', 0)
            t['failed_pages'] = ctx.stats.get('pages_failed', 0)
            t['domains_count'] = n_dom
            t['ips_count'] = n_ip
            t['current_url'] = None
            t['output_file'] = ctx.output_file
            t['ips_file'] = ctx.ips_file
            t['elapsed'] = int(time.time() - ctx.started_at)
            save_task(ctx.task_id, t)

        logger.info(
            f"Crawl {ctx.task_id} done: {n_dom} domains, {n_ip} IPs, "
            f"{ctx.stats.get('pages_visited', 0)} pages, "
            f"{int(time.time() - ctx.started_at)}s"
        )
    except Exception as e:
        logger.exception(f"finalize failed: {e}")
        t = load_task(ctx.task_id)
        if t:
            t['status'] = 'error'
            t['error_msg'] = str(e)
            save_task(ctx.task_id, t)


# ─── Orchestrator ───────────────────────────────────────────────
def _set_error(task_id, msg):
    t = load_task(task_id)
    if t:
        t['status'] = 'error'
        t['error_msg'] = msg
        save_task(task_id, t)


def run_crawler(task_id, cfg):
    ctx = CrawlContext(task_id, cfg)
    with _contexts_lock:
        _contexts[task_id] = ctx          # visible to SSE / reattach at once
    try:
        _run(ctx)
    finally:
        with _contexts_lock:
            _contexts.pop(task_id, None)


def _run(ctx):
    task_id, cfg = ctx.task_id, ctx.cfg

    if not ctx.target_domain:
        _set_error(task_id, 'Invalid start URL')
        return

    logger.info(
        f"Crawl {task_id}: {cfg['start_url']} → {ctx.target_domain} "
        f"(workers={cfg['workers']}, max_pages={cfg['max_pages']}, "
        f"max_depth={cfg['max_depth']}, scope={cfg['scope']}, "
        f"js={cfg['render_js']}, robots={cfg['respect_robots']})"
    )

    t = load_task(task_id)
    if t:
        t['status'] = 'crawling'
        t['worker_count'] = cfg['workers']
        save_task(task_id, t)

    # Seed results immediately so a reload mid-bootstrap still shows something
    with ctx.domains_lock:
        ctx.domains.add(ctx.target_domain)
    _write_results(ctx, force=True)

    # Bootstrap: robots + sitemap
    boot = _make_session()
    try:
        if cfg['respect_robots']:
            try:
                ctx.robots = _fetch_robots(boot, cfg['start_url'], cfg['timeout'])
                logger.info(f"Crawl {task_id}: robots.txt loaded")
            except Exception as e:
                logger.debug(f"robots error: {e}")

        initial_urls = {cfg['start_url']}
        if cfg['use_sitemap']:
            try:
                sm_urls = _fetch_sitemap_urls(boot, cfg['start_url'], cfg['timeout'])
                added = 0
                for u in sm_urls:
                    if (_same_scope(u, ctx.target_domain, cfg['scope'])
                            and _is_crawlable(u)):
                        initial_urls.add(u)
                        added += 1
                logger.info(f"Crawl {task_id}: sitemap → {added} URLs added")
            except Exception as e:
                logger.debug(f"sitemap error: {e}")
    finally:
        try:
            boot.close()
        except Exception:
            pass

    for u in initial_urls:
        with ctx.seen_lock:
            if u in ctx.seen:
                continue
            ctx.seen.add(u)
        with ctx.pending_lock:
            ctx.pending += 1
            ctx.frontier.put((u, 0))
        ctx.work_available.release()

    workers = []
    for i in range(cfg['workers']):
        w = threading.Thread(
            target=_worker, args=(ctx, i), daemon=True,
            name=f"crawler-w{i}",
        )
        w.start()
        workers.append(w)

    try:
        _monitor_until_done(ctx)
    except Exception as e:
        logger.exception(f"monitor crashed: {e}")
        ctx.stop_event.set()
    finally:
        ctx.stop_event.set()
        for w in workers:
            w.join(timeout=15)
        _finalize(ctx)


# ─── SSE payloads ───────────────────────────────────────────────
def _terminal(status):
    return status in ('done', 'cancelled', 'error')


def _is_crawler_task(t):
    return (t.get('type') == 'crawler'
            or str(t.get('output_file') or '').endswith('_domains.txt'))


def _build_payload(t, ctx, sent_d, sent_i, last_seq, first):
    """One SSE frame: full state on first call, deltas afterwards."""
    if ctx:
        with ctx.domains_lock:
            doms = set(ctx.domains)
        with ctx.ips_lock:
            ips = set(ctx.ips)
        with ctx.stats_lock:
            st = dict(ctx.stats)
        with ctx.pending_lock:
            pending = ctx.pending
        now = time.time()
        with ctx.log_lock:
            cur = [{'url': c['url'], 'depth': c['depth'],
                    'secs': round(now - c['t0'], 1)}
                   for c in ctx.current.values()]
            logs = [e for e in ctx.recent if e['n'] > last_seq]
            seq = ctx.log_seq
        if first:
            logs = logs[-100:]
        cur.sort(key=lambda c: -c['secs'])
        pages = st['pages_visited']
        info = {
            'progress': _progress(ctx.cfg, pages),
            'pages': pages,
            'urls_count': st['urls_found'],
            'failed': st['pages_failed'],
            'workers': st['workers_active'],
            'pending': pending,
            'elapsed': int(now - ctx.started_at),
        }
    else:
        doms = set(_read_lines(os.path.join(UPLOAD_FOLDER, t.get('output_file') or '')))
        ips = set(_read_lines(os.path.join(UPLOAD_FOLDER, t.get('ips_file') or '')))
        cur, logs, seq = [], [], last_seq
        info = {
            'progress': t.get('progress', 0),
            'pages': t.get('total_pages', 0),
            'urls_count': t.get('total_urls', 0),
            'failed': t.get('failed_pages', 0),
            'workers': 0,
            'pending': 0,
            'elapsed': t.get('elapsed', 0),
        }

    new_d = sorted(doms - sent_d, key=_dom_key)
    new_i = sorted(ips - sent_i, key=_ip_key)
    sent_d |= doms
    sent_i |= ips

    payload = {'domains': new_d, 'ips': new_i, 'current': cur, 'log': logs}
    payload.update(info)
    return payload, seq


# ─── Routes ─────────────────────────────────────────────────────
def _fmt_size(n):
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} KB"
    if n < 1024 ** 3:
        return f"{n / 1024 ** 2:.1f} MB"
    return f"{n / 1024 ** 3:.2f} GB"


def _safe_result_name(fn):
    return (bool(fn) and fn == os.path.basename(fn) and '..' not in fn
            and fn.endswith(RESULT_SUFFIXES))


def _mark_orphans():
    """Crawls left 'running' by a previous server process can never finish."""
    try:
        for tid in get_all_task_ids():
            t = load_task(tid)
            if (t and _is_crawler_task(t)
                    and t.get('status') in ('queued', 'crawling')
                    and tid not in _contexts):
                _set_error(tid, 'Crawl interrupted (server restarted). '
                                'Partial results were saved.')
    except Exception as e:
        logger.warning(f"orphan scan failed: {e}")


def register_routes(app):

    _mark_orphans()

    @app.route('/crawler/start', methods=['POST'])
    def crawler_start():
        start_url = (request.form.get('start_url') or '').strip()
        if not start_url:
            return jsonify({'error': 'start_url required'}), 400
        if not start_url.startswith(('http://', 'https://')):
            start_url = 'https://' + start_url

        def _int(name, default, lo, hi):
            try:
                v = int(request.form.get(name, default))
            except (ValueError, TypeError):
                v = default
            return max(lo, min(hi, v))

        def _bool(name, default=False):
            return request.form.get(name, str(default)).lower() in (
                '1', 'true', 'yes', 'on'
            )

        render_js = _bool('render_js', False)
        if render_js and not PLAYWRIGHT:
            return jsonify({
                'error': 'JS rendering requested but Playwright not installed. '
                         'Run: pip install playwright && playwright install chromium',
            }), 400

        workers_req = _int('workers', DEFAULT_WORKERS, 1, MAX_WORKERS)
        if render_js:
            workers_req = min(workers_req, JS_MAX_WORKERS)

        cfg = {
            'start_url': start_url,
            'max_pages': _int('max_pages', 0, 0, 500_000),
            'max_depth': _int('max_depth', 3, 1, 50),
            'workers': workers_req,
            'delay_ms': _int('delay_ms', DEFAULT_DELAY_MS, 0, 60_000),
            'timeout': _int('timeout', DEFAULT_TIMEOUT, 5, 120),
            'retries': _int('retries', 2, 0, 5),
            'max_seen': _int('max_seen', DEFAULT_MAX_SEEN, 1_000, 2_000_000),
            'respect_robots': _bool('respect_robots', True),
            'use_sitemap': _bool('use_sitemap', True),
            'render_js': render_js,
            'include_private': _bool('include_private', False),
            'scope': request.form.get('scope', 'base'),
            'output_file': '',
            'ips_file': '',
        }
        if cfg['scope'] not in ('exact', 'base'):
            cfg['scope'] = 'base'

        task_id = str(uuid.uuid4())
        host = urlparse(start_url).netloc or 'site'
        safe_host = re.sub(r'[^a-zA-Z0-9]', '_', host)
        stem = f"{safe_host}_{task_id[:8]}"
        cfg['output_file'] = f"{stem}_domains.txt"
        cfg['ips_file'] = f"{stem}_ips.txt"

        save_task(task_id, {
            'task_id': task_id,
            'type': 'crawler',
            'status': 'queued',
            'progress': 0,
            'created_at': time.time(),
            'cancelled': False,
            'start_url': start_url,
            'output_file': cfg['output_file'],
            'ips_file': cfg['ips_file'],
            'max_pages': cfg['max_pages'],
            'max_depth': cfg['max_depth'],
            'workers': cfg['workers'],
            'scope': cfg['scope'],
            'total_pages': 0,
            'total_urls': 0,
            'domains_count': 0,
            'ips_count': 0,
        })

        threading.Thread(
            target=run_crawler, args=(task_id, cfg), daemon=True,
        ).start()

        return jsonify({
            'task_id': task_id,
            'output_file': cfg['output_file'],
            'ips_file': cfg['ips_file'],
            'workers': cfg['workers'],
            'render_js': cfg['render_js'],
        })

    @app.route('/crawler/cancel/<task_id>', methods=['POST'])
    def crawler_cancel(task_id):
        t = load_task(task_id)
        if not t:
            return jsonify({'error': 'Task not found'}), 404
        t['cancelled'] = True
        save_task(task_id, t)
        return jsonify({'status': 'cancellation requested'})

    @app.route('/crawler/latest')
    def crawler_latest():
        """Running crawls first, then newest finished — lets the UI reattach."""
        items = []
        for tid in get_all_task_ids():
            t = load_task(tid)
            if not t or not _is_crawler_task(t):
                continue
            items.append({
                'task_id': tid,
                'status': t.get('status'),
                'start_url': t.get('start_url', ''),
                'created_at': t.get('created_at', 0),
            })
        items.sort(key=lambda x: (x['status'] not in ('queued', 'crawling'),
                                  -x['created_at']))
        return jsonify(items[:5])

    @app.route('/crawler/stream/<task_id>')
    def crawler_stream(task_id):
        def event_gen():
            sent_d, sent_i = set(), set()
            last_seq = 0
            first = True
            orphan_ticks = 0

            while True:
                t = load_task(task_id)
                if not t:
                    yield 'event: error\ndata: Task not found\n\n'
                    return

                ctx = _contexts.get(task_id)
                status = t.get('status')

                if not ctx and not _terminal(status):
                    orphan_ticks += 1
                    if orphan_ticks > 8:
                        _set_error(task_id, 'Crawl interrupted (server restarted). '
                                            'Partial results were saved.')
                        t = load_task(task_id) or t
                        status = t.get('status')
                else:
                    orphan_ticks = 0

                payload, last_seq = _build_payload(
                    t, ctx, sent_d, sent_i, last_seq, first)
                first = False
                payload['final'] = bool(_terminal(status) and not ctx)
                yield f"event: update\ndata: {json.dumps(payload)}\n\n"

                if payload['final']:
                    yield f"event: {status}\ndata: {t.get('error_msg', '')}\n\n"
                    return
                time.sleep(1.0)

        return Response(
            stream_with_context(event_gen()),
            mimetype='text/event-stream',
            headers={
                'Cache-Control': 'no-cache, no-transform',
                'X-Accel-Buffering': 'no',
            },
        )

    def _send_task_file(task_id, key):
        t = load_task(task_id)
        if not t or not t.get(key):
            return jsonify({'error': 'Task not found'}), 404
        fp = os.path.join(UPLOAD_FOLDER, t[key])
        if not os.path.exists(fp):
            return jsonify({'error': 'File not found'}), 404
        return send_file(fp, as_attachment=True, download_name=t[key])

    @app.route('/crawler/download_domains/<task_id>')
    def crawler_download_domains(task_id):
        return _send_task_file(task_id, 'output_file')

    @app.route('/crawler/download_ips/<task_id>')
    def crawler_download_ips(task_id):
        return _send_task_file(task_id, 'ips_file')

    @app.route('/crawler/download_domains_by_filename')
    def crawler_download_by_filename():
        fn = request.args.get('filename', '')
        if not _safe_result_name(fn):
            abort(400)
        fp = os.path.join(UPLOAD_FOLDER, fn)
        if not os.path.exists(fp):
            abort(404)
        return send_file(fp, as_attachment=True, download_name=fn)

    @app.route('/crawler/list_files')
    def crawler_list_files():
        files = []
        try:
            for f in os.listdir(UPLOAD_FOLDER):
                if f.endswith(RESULT_SUFFIXES):
                    fp = os.path.join(UPLOAD_FOLDER, f)
                    st = os.stat(fp)
                    files.append({
                        'name': f,
                        'path': f,
                        'size': st.st_size,
                        'size_str': _fmt_size(st.st_size),
                        'mtime': st.st_mtime,
                    })
        except Exception as e:
            logger.warning(f"list files error: {e}")
        files.sort(key=lambda x: -x['mtime'])
        return jsonify(files)

    @app.route('/crawler/view/<filename>')
    def crawler_view(filename):
        if not _safe_result_name(filename):
            abort(400)
        fp = os.path.join(UPLOAD_FOLDER, filename)
        if not os.path.exists(fp):
            abort(404)
        try:
            with open(fp, 'r', encoding='utf-8') as f:
                content = f.read()
            return Response(content, mimetype='text/plain')
        except Exception as e:
            return jsonify({'error': str(e)}), 500
