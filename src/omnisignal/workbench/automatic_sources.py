"""Bounded public-source readers for the workbench's leased executor.

No login extraction, challenge solving, guessed CDN renditions or business writes.
Every candidate is bound to an observed project and exact image URL.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
import base64
from contextlib import contextmanager
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from lxml import etree, html
from PIL import Image
from omnisignal.knowledge.design_sources import bound_page_declarations

from .source_adapters import SOURCE_CONFIGS, SourceAdapterError, project_identity, _document
from .sitemap import sitemap_records
from .huaban_state import feed_items, IMAGE_HOSTS as HUABAN_HOSTS

SOURCES = ('huaban', 'zcool', 'behance')
USER_AGENT = 'OmniSignalBot/0.2 (+public-source-collector)'
MAX_HTML = 8 * 1024 * 1024
MAX_IMAGE = 10 * 1024 * 1024
MAX_PROJECT_IMAGES = 100
MAX_PROJECTS_PER_RUN = 4


class SourceFailure(ValueError):
    """Fixed diagnostic codes only; never response bodies or signed URL values."""


def image_object_denied(response, url):
    """Distinguish a denial naming this object from an authentication barrier."""
    if (response.headers.get('www-authenticate') or response.headers.get('cf-mitigated')
            or response.headers.get('content-encoding', 'identity').lower() != 'identity'
            or response.headers.get('content-type', '').partition(';')[0].strip().lower()
            not in ('application/xml', 'text/xml')):
        return False
    try:
        body = next(response.iter_bytes(chunk_size=4097), b'')
        if len(body) > 4096:
            return False
        error = etree.fromstring(body, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except (httpx.HTTPError, etree.XMLSyntaxError):
        return False
    return (error.tag == 'Error' and error.findtext('Code') in ('AccessDenied', 'NoSuchKey', 'RequestHasExpired')
            and error.findtext('Key') == unquote(urlsplit(url).path).lstrip('/'))


def source_proxy(source):
    """Explicit Behance-only local network adapter, never an ambient global proxy."""
    value = os.getenv('OMNISIGNAL_BEHANCE_PROXY_URL', '').strip() if source == 'behance' else ''
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ('http', 'https') or parsed.hostname not in ('127.0.0.1', '::1')
                or not parsed.port or parsed.username or parsed.password
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment
                or any(ord(c) < 33 for c in value)):
            raise ValueError()
    except ValueError:
        raise SourceFailure('source_proxy_config_invalid') from None
    return value.rstrip('/')


def robots_text(document):
    """Accept rules or a browser's inert plaintext wrapper, never a challenge page."""
    if not isinstance(document, str) or len(document.encode()) > 512 * 1024:
        raise SourceFailure('robots_unavailable')
    if re.search(r'<(?:!doctype\b|/?[a-z][^>]*>)', document, re.I):
        try:
            doc = html.fromstring(document)
            # Browser rendering of text/plain may wrap it in <pre>. Executable or
            # visual pages are not a source of policy even if they quote rules.
            if any(str(node.tag).lower() not in ('html', 'head', 'meta', 'title', 'body', 'pre')
                   for node in doc.iter() if isinstance(node.tag, str)):
                raise SourceFailure('robots_access_challenge')
            bodies = doc.xpath('//body')
            if len(bodies) != 1:
                raise SourceFailure('robots_unavailable')
            document = bodies[0].text_content()
        except (etree.ParserError, ValueError) as exc:
            if isinstance(exc, SourceFailure):
                raise
            raise SourceFailure('robots_unavailable') from None
    if not re.search(r'^\s*user-agent\s*:', document, re.I | re.M):
        raise SourceFailure('robots_unavailable')
    return document


def browser_failure_code(stderr):
    """Map bounded engine diagnostics to fixed codes; never return their text."""
    message = stderr[:16384].decode('utf-8', errors='replace').lower()
    if re.search(r'(?:http(?: status)?|status(?: code)?)\s*[:=]?\s*(401|403|429)\b', message):
        return 'access_denied'
    if any(marker in message for marker in ('timed out', 'timeout', 'deadline exceeded')):
        return 'browser_timeout'
    if any(marker in message for marker in ('could not resolve', 'connection refused', 'connection reset',
                                           'connecterror', 'connection error', 'network error', 'net::err_',
                                           'dns error', 'tls error', 'certificate verify', 'failed to connect')):
        return 'browser_network_error'
    return 'browser_process_failed'


def public_url(url, hosts):
    try:
        p = urlsplit(url)
        if p.scheme != 'https' or p.hostname not in hosts or p.username or p.password or p.port not in (None, 443):
            raise ValueError()
        if any(ord(c) < 32 for c in url) or '\\' in url or len(url) > 4096:
            raise ValueError()
    except (TypeError, ValueError):
        raise SourceFailure('outside_source_scope') from None
    return url


def require_public_dns(url):
    try:
        addresses = socket.getaddrinfo(urlsplit(url).hostname, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
            raise SourceFailure('private_address')
    except OSError:
        raise SourceFailure('dns_unavailable') from None


def page_document(document, url, source, status=200):
    if status != 200:
        raise SourceFailure('access_denied' if status in (401, 403, 429) else 'page_http_error')
    if not isinstance(document, str) or not document or len(document.encode()) > MAX_HTML:
        raise SourceFailure('invalid_document')
    try:
        doc = _document(document)
    except SourceAdapterError as exc:
        raise SourceFailure(str(exc)) from None
    title = ' '.join(doc.xpath('//title/text()')).strip()
    visible = ' '.join(doc.xpath('//body//text()[not(ancestor::script) and not(ancestor::style)]'))
    if any(marker in title.lower() for marker in ('access denied', 'verify you are human', '访问验证', '人机验证', '异常访问')):
        raise SourceFailure('challenge')
    if any(marker in visible[:1500] for marker in ('异常访问', '访问被阻止', '请完成安全验证')):
        raise SourceFailure('challenge')
    public_url(url, SOURCE_CONFIGS[source]['page_hosts'])
    return doc


def _meta(doc, name):
    return doc.xpath('//meta[@property=$name or @name=$name]/@content', name=name)


def _bound_page(doc, source, url):
    identity = project_identity(source, url)
    try:
        declarations = bound_page_declarations(doc, url, identity['project_id'],
                                               lambda value: project_identity(source, value)['project_id'])
    except ValueError:
        raise SourceFailure('identity_conflict') from None
    return identity, declarations


def _candidate(url, source, basis):
    hosts = HUABAN_HOSTS if source == 'huaban' else SOURCE_CONFIGS[source]['image_hosts']
    return {'url': public_url(url, hosts), 'basis': basis}


def parse_zcool(document, url, status=200):
    doc = page_document(document, url, 'zcool', status)
    identity, bound = _bound_page(doc, 'zcool', url)
    # A matching canonical/OG identity is required before scanning detail DOM.
    if not bound:
        raise SourceFailure('identity_unverified')
    candidates = []
    for image in doc.xpath('//img[@data-src]'):
        value = image.get('data-src') or ''
        if 'saveexif' not in value:
            continue
        try:
            candidates.append(_candidate(urljoin(url, value), 'zcool', 'project-detail'))
        except SourceFailure:
            continue
    if not candidates:
        for value in _meta(doc, 'og:image'):
            candidates.append(_candidate(urljoin(url, value), 'zcool', 'project-cover'))
    return _project(identity, doc, candidates)


def _behance_module_image(module):
    """Choose a rendition actually declared by this module, preserving its URL."""
    options = []

    def add(value, width=0, priority=0):
        if not isinstance(value, str):
            return
        try:
            candidate = _candidate(value, 'behance', 'project-detail')
            if not urlsplit(value).path.startswith('/project_modules/'):
                return
        except SourceFailure:
            return
        # Missing or malformed dimensions cannot outrank a declared size.
        if not isinstance(width, int) or isinstance(width, bool) or width <= 0:
            width = 0
        options.append((width, priority, candidate))

    sizes = module.get('imageSizes')
    if isinstance(sizes, dict):
        available = sizes.get('allAvailable')
        if isinstance(available, list):
            for entry in available[:200]:
                if isinstance(entry, dict):
                    add(entry.get('url'), entry.get('width'), 1)
        for priority, key in enumerate(('disp', '1400', 'fs', 'source'), start=2):
            for name in (key, 'size_' + key):
                bucket = sizes.get(name)
                if isinstance(bucket, dict):
                    # Current schema uses url/width; older fixtures expose format keys.
                    add(bucket.get('url'), bucket.get('width'), priority)
                    for format_key in ('jpeg', 'jpg', 'png', 'webp'):
                        add(bucket.get(format_key), bucket.get('width'), priority)
                else:
                    add(bucket, priority=priority)
        bucket = sizes.get('size_max_1200')
        if isinstance(bucket, dict):
            add(bucket.get('url'), bucket.get('width'), 2)
    add(module.get('src'), module.get('width'))
    return max(options, key=lambda item: (item[0], item[1]))[2] if options else None


def parse_behance(document, url, status=200):
    doc = page_document(document, url, 'behance', status)
    identity, _ = _bound_page(doc, 'behance', url)
    raw = doc.xpath('//script[@id="beconfig-store_state"]/text()')
    try:
        state = json.loads(raw[0])
        project = state['project']['project']
        if str(project.get('id')) != identity['native_id']:
            raise SourceFailure('identity_conflict')
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, SourceFailure):
            raise
        raise SourceFailure('project_state_missing') from None
    from .source_completeness import behance_snapshot
    candidates, completeness = behance_snapshot(state['project'], identity['native_id'], _behance_module_image)
    if 'module_project_conflict' in completeness['issues']:
        raise SourceFailure('identity_conflict')
    # Covers are an explicit separate kind; no whole-state/recommendation fallback.
    covers = project.get('covers') or {}
    for entry in covers.get('allAvailable', []) if isinstance(covers, dict) else []:
        if isinstance(entry, dict) and isinstance(entry.get('url'), str) and '/original/' in entry['url']:
            candidates.append(_candidate(entry['url'], 'behance', 'project-cover'))
            break
    result = _project(identity, doc, candidates)
    result['completeness'] = completeness
    return result


def _project(identity, doc, candidates):
    unique = {item['url']: item for item in candidates}
    if not unique:
        raise SourceFailure('project_images_missing')
    title = (_meta(doc, 'og:title') or doc.xpath('//title/text()') or [identity['native_id']])[0]
    description = (_meta(doc, 'og:description') or _meta(doc, 'description') or [''])[0]
    return {**identity, 'title': str(title)[:500], 'description': str(description)[:4000],
            'images': list(unique.values())[:MAX_PROJECT_IMAGES]}


def parse_huaban(document, status=200):
    doc = page_document(document, 'https://huaban.com/', 'huaban', status)
    result = []
    for item in feed_items(document):
        if not item['thumbnail']:
            continue
        observed = item['thumbnail']
        # Prefer the largest declared srcset; never synthesize a rendition URL.
        nodes = doc.xpath('//a[contains(@href,$id)]//img', id='/pins/'+item['native_id'])
        for node in nodes[:1]:
            variants = []
            for part in (node.get('srcset') or '').split(','):
                fields = part.strip().split()
                if len(fields) == 2 and re.fullmatch(r'\d+w', fields[1]):
                    variants.append((int(fields[1][:-1]), fields[0]))
            if variants:
                observed = max(variants)[1]
            if node.get('data-original'):
                observed = node.get('data-original')
        identity = project_identity('huaban', item['project_url'])
        result.append({**identity, 'title': item.get('alt') or '花瓣采集 '+identity['native_id'],
                       'description': '', 'images': [_candidate(observed, 'huaban', 'listing-preview')]})
    if not result:
        raise SourceFailure('listing_structure_or_access_unavailable')
    return result


def huaban_discovery_links(document, page_url):
    """Follow only observed public board/next anchors; never invent cursors."""
    doc = _document(document)
    result = []
    for node in sorted(doc.xpath('//a[@href] | //link[@rel="next"][@href]'), key=lambda n: 'next' not in (n.get('rel') or '').split()):
        raw = urljoin(page_url, node.get('href'))
        try:
            url = public_url(raw, ('huaban.com',))
        except SourceFailure:
            continue
        parts = urlsplit(url)
        board = re.fullmatch(r'/boards/\d+/?', parts.path)
        next_page = 'next' in (node.get('rel') or '').split()
        if not board and not (next_page and (parts.path == '/' or re.fullmatch(r'/boards/\d+/?', parts.path))):
            continue
        if parts.fragment or len(url) > 1000:
            continue
        if url not in result and url != page_url:
            result.append(url)
    return result[:8]


def parse_huaban_detail(document, url, status=200):
    """Use only the requested Pin's declared original, never feed/recommendation images."""
    doc = page_document(document, url, 'huaban', status)
    try:
        identity, declarations = _bound_page(doc, 'huaban', url)
    except SourceAdapterError:
        raise SourceFailure('identity_conflict') from None
    if 'canonical' not in declarations:
        raise SourceFailure('identity_unverified')
    raw = doc.xpath('//script[@id="__NEXT_DATA__"]/text()')
    try:
        if len(raw) != 1:
            raise ValueError()
        state = json.loads(raw[0])
        query_pin = state['query']['pinId']
        pin = state['props']['pageProps']['pin']
        file = pin['file']
        if not isinstance(pin, dict) or not isinstance(file, dict):
            raise ValueError()
        pin_id = pin['pin_id']
    except (KeyError, TypeError, ValueError):
        raise SourceFailure('project_state_missing') from None
    if (str(query_pin) != identity['native_id']
            or str(pin_id) != identity['native_id']):
        raise SourceFailure('identity_conflict')
    if pin.get('is_private') not in (None, False, 0):
        raise SourceFailure('access_denied')
    width, height = file.get('width'), file.get('height')
    key = file.get('key')
    # Observed legacy Huaban Pins declare JPEG as image/jpg. Normalize only
    # this exact alias; image() still verifies the actual decoded MIME/size.
    declared_type = file.get('type')
    if declared_type == 'image/jpg':
        declared_type = 'image/jpeg'
    if (type(width) is not int or type(height) is not int
            or min(width, height) < 32 or max(width, height) > 100_000
            or type(file.get('frames')) is not int or file['frames'] != 1
            or declared_type not in ('image/jpeg', 'image/png', 'image/webp')
            or not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,200}', key)
            or not isinstance(file.get('url'), str)):
        raise SourceFailure('invalid_image_metadata')
    # A valid identity-bound declaration may exceed our decode budget. Keep
    # it as a candidate so the durable task records a pre-upload refusal;
    # rejecting the entire detail here would starve every subsequent Pin.
    # image() enforces the same 40MP ceiling before any image HTTP request.
    candidate = _candidate(file['url'], 'huaban', 'project-detail')
    if urlsplit(candidate['url']).path != '/' + key:
        raise SourceFailure('identity_conflict')
    candidate.update(declared_width=width, declared_height=height,
                     declared_type=declared_type)
    return _project(identity, doc, [candidate])


def evidence(project, candidate, data):
    return {'basis': candidate['basis'], 'source_id': project['source_id'],
            'native_id': project['native_id'], 'project_id': project['project_id'],
            'page_url': project['source_url'], 'image_sha256': hashlib.sha256(data).hexdigest(),
            'image_url_sha256': hashlib.sha256(candidate['url'].encode()).hexdigest(),
            'observed_at': datetime.now(timezone.utc).isoformat(), 'collector_version': 'leased-sources-v1'}


class PublicReader:
    capture_project_snapshot = False

    def __init__(self, source, before_request=lambda: None, *, client=None, render=None):
        if source not in SOURCES:
            raise SourceFailure('unsupported_source')
        self.source, self.before_request = source, before_request
        transport = os.getenv('OMNISIGNAL_SOURCE_TRANSPORT', 'moli')
        if transport not in ('moli', 'public-http'):
            raise SourceFailure('source_transport_invalid')
        self.direct = transport == 'public-http'
        self.proxy = None if self.direct else source_proxy(source)
        options = {'trust_env': False} if self.direct else ({'proxy': self.proxy, 'trust_env': False} if self.proxy else {})
        self.client = client or httpx.Client(timeout=25, follow_redirects=False, headers={'User-Agent': USER_AGENT}, **options)
        self._owns_client = client is None
        self.render = render or self._moli
        self.rules = {}
        self.last_request = 0.0
        self.request_count = 0
        self.timings = {}
        self.timing_counts = {}
        self.discovery_exhausted = False
        self._discovery_cursor = None

    @contextmanager
    def timed(self, stage):
        started = time.monotonic()
        try:
            yield
        finally:
            self.timings[stage + '_seconds'] = round(self.timings.get(stage + '_seconds', 0) + time.monotonic() - started, 6)
            self.timing_counts[stage + '_count'] = self.timing_counts.get(stage + '_count', 0) + 1

    def _remember_discovery(self, document, page_url):
        if self._discovery_cursor is None:
            return
        queue = self._discovery_cursor.setdefault('discovery_pages', [])
        completed = set(self._discovery_cursor.get('discovery_seen', []))
        for url in huaban_discovery_links(document, page_url):
            if (url != self._discovery_cursor.get('discovery_page') and url not in queue and len(queue) < 8
                    and hashlib.sha256(url.encode()).hexdigest()[:24] not in completed):
                queue.append(url)

    def _huaban_projects(self, cursor):
        self._discovery_cursor = cursor
        day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        if cursor.get('discovery_day') != day:
            cursor['discovery_seen'] = []
            cursor['discovery_day'] = day
        queue = cursor.setdefault('discovery_pages', [])
        if not isinstance(queue, list):
            queue = cursor['discovery_pages'] = []
        page = cursor.get('discovery_page') or 'https://huaban.com/'
        visited = set()
        known = set(cursor.get('seen', []))
        for _ in range(3):
            # Revalidate persisted URLs as well as newly observed links.
            public_url(page, ('huaban.com',))
            if urlsplit(page).path != '/' and not re.fullmatch(r'/boards/\d+/?', urlsplit(page).path):
                raise SourceFailure('outside_source_scope')
            if page in visited:
                break
            visited.add(page)
            document, status = self.page(page)
            entries = parse_huaban(document, status)
            cursor['discovery_page'] = page
            self._remember_discovery(document, page)
            fresh = [entry for entry in entries if hashlib.sha256(('huaban-detail-v1:' + entry['source_url']).encode()).hexdigest()[:24] not in known]
            if fresh:
                self.discovery_exhausted = False
                return fresh
            page_key = hashlib.sha256(page.encode()).hexdigest()[:24]
            cursor['discovery_seen'] = (cursor.get('discovery_seen', []) + [page_key])[-64:]
            completed = set(cursor['discovery_seen'])
            queue[:] = [url for url in queue if url not in visited and hashlib.sha256(url.encode()).hexdigest()[:24] not in completed]
            if not queue:
                self.discovery_exhausted = True
                cursor['discovery_page'] = 'https://huaban.com/'
                return []
            page = queue.pop(0)
            cursor['discovery_page'] = page
        self.discovery_exhausted = not bool(queue or page not in visited)
        return []

    def close(self):
        if self._owns_client:
            self.client.close()

    def _before(self, url):
        self.before_request()
        if self.request_count >= 120:
            raise SourceFailure('request_limit')
        require_public_dns(url)
        wait = max(0, 2 - (time.monotonic()-self.last_request))
        if wait:
            time.sleep(wait)
        self.last_request = time.monotonic()
        self.request_count += 1
        self.timing_counts['request_count'] = self.request_count

    def _get(self, url, maximum, *, redirect_hosts=None):
        try:
            for hop in range(3):
                self._before(url)
                with self.client.stream('GET', url) as response:
                    status = response.status_code
                    if status in (301, 302, 303, 307, 308) and redirect_hosts:
                        if hop == 2:
                            raise SourceFailure('source_redirect_limit')
                        location = response.headers.get('location')
                        if not location:
                            raise SourceFailure('source_http_error')
                        # Follow only a real CDN Location, never guessed renditions.
                        # Each hop has its own allowlist/DNS/lease/budget check.
                        url = public_url(urljoin(url, location), redirect_hosts)
                        continue
                    if status != 200:
                        if redirect_hosts and status in (404, 410):
                            raise SourceFailure(f'image_http_{status}')
                        if redirect_hosts and status == 403 and image_object_denied(response, url):
                            raise SourceFailure('image_http_403')
                        if status == 429:
                            raise SourceFailure('source_rate_limited')
                        if redirect_hosts and status in (500, 502, 503, 504):
                            raise SourceFailure('source_network_error')
                        raise SourceFailure('access_denied' if status in (401, 403) else 'source_http_error')
                    content = bytearray()
                    heartbeat_at = time.monotonic()
                    for chunk in response.iter_bytes():
                        if time.monotonic() - heartbeat_at >= 30:
                            self.before_request()
                            heartbeat_at = time.monotonic()
                        content.extend(chunk)
                        if len(content) > maximum:
                            raise SourceFailure('response_too_large')
                    return bytes(content)
        except httpx.HTTPError:
            raise SourceFailure('source_network_error') from None

    def check(self, url):
        p = urlsplit(url)
        origin = f'{p.scheme}://{p.netloc}'
        if origin not in self.rules:
            try:
                raw = robots_text(self._get(origin+'/robots.txt', 512*1024).decode('utf-8-sig'))
            except (SourceFailure, UnicodeError, ValueError) as error:
                if self.direct:
                    # A refused/unavailable policy ends the attempt on this route.
                    if isinstance(error, SourceFailure) and str(error).startswith('robots_'):
                        raise
                    raise SourceFailure('robots_unavailable') from None
                # Same normal browser and declared collector identity as page
                # requests. No rule bypass, cookie extraction or challenge solving.
                self._before(origin+'/robots.txt')
                try:
                    with self.timed('render'):
                        document, status = self.render(origin+'/robots.txt')
                    if status != 200:
                        raise SourceFailure('robots_unavailable')
                    raw = robots_text(document)
                except SourceFailure as exc:
                    code = str(exc)
                    if code in ('browser_timeout', 'browser_network_error'):
                        code = 'robots_network_error'
                    elif not code.startswith(('robots_', 'browser_')):
                        code = 'robots_unavailable'
                    if code == str(exc):
                        raise  # retain safe browser errno diagnostics unchanged
                    raise SourceFailure(code) from None
            rule = RobotFileParser(); rule.parse(raw.splitlines()); self.rules[origin] = rule
        rule = self.rules[origin]
        if not rule.can_fetch(USER_AGENT, url):
            raise SourceFailure('robots_denied')
        delay = rule.crawl_delay(USER_AGENT) or rule.crawl_delay('*') or 0
        if delay > 60:
            raise SourceFailure('crawl_delay_exceeds_budget')
        wait = delay - (time.monotonic()-self.last_request)
        if wait > 0:
            time.sleep(wait)
            self.before_request()

    def _moli(self, url):
        from .browser_admission import browser_slot, BrowserAdmissionError
        binary = os.getenv('MOLI_BIN', str(Path(os.getenv('LOCALAPPDATA',''))/'Moli/bin/moli.exe'))
        # Behance's observed connection may exceed the old 10s transport cutoff.
        # One bounded normal request, with no retry or identity/proxy changes.
        slow_source = self.source == 'behance'
        huaban_detail = self.source == 'huaban' and re.fullmatch(r'/pins/\d+/?', urlsplit(url).path)
        command = [binary, 'fetch', '--dump', 'json', '--user-agent', USER_AGENT,
                   '--block-private-networks',
                   '--wait', 'domcontentloaded' if huaban_detail else 'domstable',
                   '--timeout', '45000' if slow_source else '30000',
                   '--http-connect-timeout', '25000' if slow_source else '10000',
                   '--http-max-response-size', str(MAX_HTML)]
        if self.proxy:
            command += ['--http-proxy', self.proxy]
        if huaban_detail:
            # The identity-bound SSR state is sufficient; recommendation widgets
            # can keep mutating long after it is available.
            command += ['--wait-selector', 'script#__NEXT_DATA__']
        command.append(url)
        try:
            # All same-account source processes share this separate browser
            # lock. before_request is the source-lease heartbeat, not _before's
            # source HTTP counter; waiting does not spend request quota again.
            with browser_slot(wait_seconds=60, heartbeat=self.before_request):
                self.before_request()
                try:
                    p = subprocess.run(command, capture_output=True, timeout=60 if slow_source else 45)
                except FileNotFoundError:
                    raise SourceFailure('browser_not_found') from None
                except OSError as exc:
                    failure = SourceFailure('browser_process_failed')
                    failure.diagnostic = {'stage': 'browser_spawn',
                        'errno': exc.errno if type(exc.errno) is int else None,
                        'winerror': getattr(exc, 'winerror', None) if type(getattr(exc, 'winerror', None)) is int else None}
                    raise failure from None
        except BrowserAdmissionError as exc:
            if str(exc) in ('browser_busy', 'browser_admission_stopped'):
                raise  # caller must retain discovery/task progress and wait
            raise SourceFailure(str(exc)) from None
        except subprocess.TimeoutExpired:
            raise SourceFailure('browser_timeout') from None
        except OSError:
            raise SourceFailure('browser_lock_failed') from None
        if p.returncode:
            raise SourceFailure(browser_failure_code(getattr(p, 'stderr', b'')))
        if len(p.stdout) > 4*MAX_HTML:
            raise SourceFailure('response_too_large')
        try:
            data = json.loads(p.stdout.decode('utf-16' if p.stdout[:2] in (b'\xff\xfe',b'\xfe\xff') else 'utf-8-sig'))
            if not isinstance(data, dict) or type(data.get('status')) is not int:
                raise ValueError()
            document = data.get('html')
            if document is None and isinstance(data.get('body_base64'), str):
                document = base64.b64decode(data['body_base64'], validate=True).decode('utf-8-sig')
            if not isinstance(document, str) or not isinstance(data.get('final_url', url), str):
                raise ValueError()
        except (ValueError, UnicodeError):
            raise SourceFailure('browser_response_invalid') from None
        final = data.get('final_url') or url
        if final.startswith(('chrome-error:', 'about:neterror')):
            raise SourceFailure('browser_error_page')
        if urlsplit(final)._replace(fragment='') != urlsplit(url)._replace(fragment=''):
            failure = SourceFailure('identity_conflict')
            # Retain the conflict. Only this narrow, challenge-free homepage
            # transition may be considered by the separate project scheduler.
            if self.source == 'zcool' and final == 'https://www.zcool.com.cn/':
                try:
                    identity = project_identity('zcool', url)
                    doc = page_document(document, final, 'zcool', data['status'])
                    canonical = doc.xpath('//link[@rel="canonical"]/@href')
                    og = _meta(doc, 'og:url')
                    if (canonical and og and not doc.xpath('//input[translate(@type,"PASSWORD","password")="password"]')
                            and all(urljoin(final, v) == final for v in canonical + og)):
                        failure.project_proof = {'kind': 'zcool_project_to_home',
                            'source_url': identity['source_url'], 'final_url': final,
                            'status': 200, 'canonical_home': True, 'og_home': True,
                            'body_sha256': hashlib.sha256(document.encode()).hexdigest()}
                except (SourceFailure, SourceAdapterError):
                    pass
            raise failure
        return document, data['status']

    def page(self, url):
        public_url(url, SOURCE_CONFIGS[self.source]['page_hosts'])
        self.check(url)
        with self.timed('render'):
            if self.direct:
                # These three parsers consume declared HTML/embedded project data.
                # _get applies the lease, DNS, size and redirect policy exactly once.
                try:
                    document, status = self._get(url, MAX_HTML).decode('utf-8-sig'), 200
                except UnicodeError:
                    raise SourceFailure('invalid_document') from None
            else:
                self._before(url)
                document, status = self.render(url)
        page_document(document, url, self.source, status)
        return document, status

    def xml(self, url):
        public_url(url, SOURCE_CONFIGS[self.source]['page_hosts'])
        self.check(url)
        try:
            return [location for location, _ in sitemap_records(self._get(url, MAX_HTML))]
        except etree.XMLSyntaxError:
            raise SourceFailure('sitemap_invalid') from None

    def projects(self, cursor):
        with self.timed('discovery'):
            return self._projects(cursor)

    def _projects(self, cursor):
        if self.source == 'huaban':
            return self._huaban_projects(cursor)
        if self.source == 'behance':
            shards = self.xml('https://www.behance.net/sitemap')
            shard = 'https://www.behance.net/sitemap/recent_projects'
            if shard not in shards:
                raise SourceFailure('sitemap_structure_changed')
        else:
            shards = self.xml('https://www.zcool.com.cn/sitemap.xml')
            shards = sorted([u for u in shards if re.fullmatch(r'https://www\.zcool\.com\.cn/sitemap_works_\d{4}_\d{2}\.xml',u)],reverse=True)
            if not shards:
                raise SourceFailure('sitemap_structure_changed')
            shard = cursor.get('shard') if cursor.get('shard') in shards else shards[0]
            cursor['shard'] = shard
            # Independent of the active archive position. Old v1 cursors
            # have no watermark: only the current shard is known to them.
            if not cursor.get('discovery_page'):
                cursor['discovery_page'] = shard
        urls=[]; seen_urls=set()
        for url in self.xml(shard):
            try:
                identity=project_identity(self.source,url)
            except SourceAdapterError:
                continue
            if identity['source_url'] not in seen_urls:
                urls.append(identity['source_url'])
                seen_urls.add(identity['source_url'])
        anchor = cursor.get('anchor')
        start = urls.index(anchor)+1 if anchor in urls else 0
        selected = urls[start:start+MAX_PROJECTS_PER_RUN]
        if not selected and self.source == 'behance':
            known=set(cursor.get('seen',[]))
            selected=[url for url in urls if hashlib.sha256(url.encode()).hexdigest()[:24] not in known][:MAX_PROJECTS_PER_RUN]
        pending = cursor.get('pending_url')
        if pending and pending in urls and pending not in selected:
            selected.insert(0,pending)
        if not selected and self.source == 'zcool':
            # Move only at a completed shard boundary. Visit newly listed
            # months oldest-first so several months arriving together survive
            # a restart. The one-item queue bookmarks unfinished backfill.
            watermark = cursor['discovery_page']
            newer = next((item for item in reversed(shards) if item > watermark), None)
            older = shards[shards.index(shard) + 1:]
            if newer:
                cursor.setdefault('discovery_pages', older[:1])
                cursor.update(shard=newer, discovery_page=newer, anchor=None)
            elif 'discovery_pages' in cursor:
                remaining = cursor['discovery_pages']
                if remaining:
                    # Index entries can disappear. Resume with the closest
                    # remaining older shard, using only this fetched index.
                    resume = next((item for item in shards if item <= remaining[0]), None)
                    if resume:
                        cursor.update(shard=resume, anchor=None)
                        del cursor['discovery_pages']
                    else:
                        cursor['discovery_pages'] = []
            elif older:
                cursor.update(shard=older[0], anchor=None)
        return [{'source_url':url} for url in selected[:MAX_PROJECTS_PER_RUN]]

    def project(self, entry):
        with self.timed('detail'):
            return self._project(entry)

    def _project(self, entry):
        if self.source == 'huaban':
            document, status = self.page(entry['source_url'])
            project = parse_huaban_detail(document, entry['source_url'], status)
            self._remember_discovery(document, entry['source_url'])
            if self.capture_project_snapshot:
                project['source_capture'] = {'html': document, 'http_status': status}
            return project
        document,status=self.page(entry['source_url'])
        project = (parse_zcool if self.source=='zcool' else parse_behance)(document,entry['source_url'],status)
        if self.capture_project_snapshot:
            project['source_capture'] = {'html': document, 'http_status': status}
        return project

    def image(self, candidate):
        public_url(candidate['url'], HUABAN_HOSTS if self.source=='huaban' else SOURCE_CONFIGS[self.source]['image_hosts'])
        if self.source == 'huaban':
            width, height = candidate.get('declared_width'), candidate.get('declared_height')
            if (candidate.get('basis') != 'project-detail'
                    or type(width) is not int or type(height) is not int
                    or min(width, height) < 32 or width * height > 40_000_000
                    or candidate.get('declared_type') not in ('image/jpeg', 'image/png', 'image/webp')):
                raise SourceFailure('invalid_image')
        # Image is the exact resource observed on the already checked project.
        image_hosts = list(HUABAN_HOSTS if self.source=='huaban' else SOURCE_CONFIGS[self.source]['image_hosts'])
        if self.source == 'behance':
            # Observed HTTPS redirect from the project's legacy CDN. Allow this
            # exact rendition host for transport; preserve the page's URL as
            # provenance and do not relax parsing to arbitrary Behance hosts.
            image_hosts.append('mir-cdn.behance.net')
        with self.timed('download'):
            data=self._get(candidate['url'],MAX_IMAGE,redirect_hosts=image_hosts)
        with self.timed('validation'):
            self._validate_image(data, candidate)
        return data

    def _validate_image(self, data, candidate):
        try:
            with Image.open(io.BytesIO(data)) as image:
                if (image.format not in ('JPEG','PNG','WEBP') or getattr(image,'n_frames',1)!=1
                        or min(image.size)<32 or image.width*image.height>40_000_000):
                    raise SourceFailure('unsupported_image')
                if self.source == 'huaban' and (
                        image.size != (candidate['declared_width'], candidate['declared_height'])
                        or Image.MIME.get(image.format) != candidate['declared_type']):
                    raise SourceFailure('invalid_image')
                image.verify()
        except (OSError, ValueError, Image.DecompressionBombError):
            raise SourceFailure('invalid_image') from None
        return data
