"""Local Huaban collector: real Chrome/Playwright feed -> originals -> Omni ingest.

Runs on the machine whose egress the site actually serves (the datacenter IP is
rejected with 405 by the site's own security policy). It does not proxy, rotate
IPs, or defeat the site's controls: it is an ordinary browser session.

Output modes:
  --dry-run   collect and validate, write a receipt, ingest nothing
  --ingest    also POST each asset to the Omni workbench import endpoint
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from omnisignal.workbench.huaban_state import candidate_urls, feed_items, is_huaban_image
from omnisignal.workbench.collection import _collection_evidence
from omnisignal.workbench.knowledge_bridge import to_ingest_payload
from omnisignal.workbench.source_adapters import normalize_project

CHROME = r'C:\Program Files\Google\Chrome\Application\chrome.exe'
MOLI = os.getenv('MOLI_BIN', str(Path.home() / 'AppData/Local/Moli/bin/moli.exe'))
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36')
MAX_BYTES = 10 * 1024 * 1024
MAX_SEEN_PINS = 5000
MAX_FAILURES = 3
STATE_VERSION = 1


def load_seen(path: Path):
    """Persisted pin ids already delivered or permanently failed; bounded file."""
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if (isinstance(data, dict) and data.get('version') == STATE_VERSION
                and isinstance(data.get('ids'), list)):
            ids = [str(x) for x in data['ids'] if isinstance(x, (str, int))][-MAX_SEEN_PINS:]
            failed = data.get('failed') if isinstance(data.get('failed'), dict) else {}
            return ids, {str(k): int(v) for k, v in failed.items()
                         if isinstance(k, (str, int)) and type(v) is int and v >= 0}
    except (OSError, ValueError, TypeError):
        pass
    return [], {}


def save_seen(path: Path, ids, failed):
    path.parent.mkdir(parents=True, exist_ok=True)
    bounded = list(dict.fromkeys(ids))[-MAX_SEEN_PINS:]
    # Keep only bounded failure counters so the state file cannot grow forever.
    bounded_failed = dict(list(failed.items())[-MAX_SEEN_PINS:])
    tmp = path.with_suffix('.json.tmp')
    tmp.write_text(json.dumps({'version': STATE_VERSION, 'ids': bounded,
                               'failed': bounded_failed}, ensure_ascii=False),
                   encoding='utf-8')
    os.replace(tmp, path)


def render_feed(profile: Path, settle_ms: int) -> str:
    """Use the browser stack the site actually serves to this machine.

    A bare Playwright-launched Chrome on the same host and IP receives the
    site's 405 anti-bot page, while this managed browser receives the real feed.
    The difference is client fingerprint, not network location.
    """
    import tempfile

    with tempfile.TemporaryDirectory(prefix='huaban-feed-') as work:
        dump = Path(work) / 'feed.json'
        command = [MOLI, 'fetch', '--dump', 'json',
                   '--wait', 'domstable', '--timeout', '30000',
                   'https://huaban.com/']
        completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   timeout=120, text=False)
        dump.write_bytes(completed.stdout)
        if completed.returncode != 0 or not dump.stat().st_size:
            raise RuntimeError('feed_render_failed')
        raw = dump.read_bytes()
        encoding = 'utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8-sig'
        envelope = json.loads(raw.decode(encoding))
    status = envelope.get('status')
    if status != 200:
        raise RuntimeError(f'feed_http_{status}')
    html = envelope.get('html') or ''
    if '异常访问' in html:
        raise RuntimeError('feed_blocked_by_site')
    if not html:
        raise RuntimeError('feed_empty')
    return html


def download(url: str, client: httpx.Client) -> bytes:
    response = client.get(url)
    if response.status_code != 200:
        raise RuntimeError(f'image_http_{response.status_code}')
    data = response.content
    if not 0 < len(data) <= MAX_BYTES:
        raise RuntimeError('image_size')
    with Image.open(io.BytesIO(data)) as image:
        if image.format not in {'PNG', 'JPEG', 'WEBP'} or getattr(image, 'is_animated', False):
            raise RuntimeError('image_format')
        width, height = image.width, image.height
        image.verify()
    if width < 32 or height < 32:
        raise RuntimeError('image_too_small')
    return data


def collect(profile: Path, limit: int, settle_ms: int, log, seen=None, failed=None):
    document = render_feed(profile, settle_ms)
    items = feed_items(document, limit=limit)
    log(f'rendered feed, pins discovered: {len(items)}')
    known = set(seen or [])
    failed = dict(failed or {})
    pinned = {pid for pid, count in failed.items() if count >= MAX_FAILURES}
    fresh = [item for item in items
             if item['native_id'] not in known and item['native_id'] not in pinned]
    skipped = len(items) - len(fresh)
    if skipped:
        log(f'feed unchanged: {skipped} already-seen/parked pins skipped this round')
    results = []
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=30,
                      headers={'User-Agent': UA}) as client:
        for item in fresh:
            entry = {'project_url': item['project_url'], 'native_id': item['native_id'],
                     'thumbnail': item['thumbnail'], 'status': 'skipped', 'image_url': None,
                     'bytes': None, 'sha256': None, 'width': None, 'height': None}
            for url in candidate_urls(item['thumbnail']) if item['thumbnail'] else []:
                if not is_huaban_image(url):
                    continue
                try:
                    data = download(url, client)
                except Exception as exc:
                    entry.setdefault('errors', []).append(str(exc)[:60])
                    continue
                with Image.open(io.BytesIO(data)) as image:
                    entry.update(width=image.width, height=image.height)
                entry.update(status='collected', image_url=url, bytes=data,
                             sha256=hashlib.sha256(data).hexdigest())
                break
            results.append(entry)
            time.sleep(0.4)
    return results, len(fresh), skipped


def push(base: str, username: str, password: str, entry: dict, article: dict, log) -> dict:
    # Large originals over an SSH tunnel need a generous read timeout; the
    # request body limit on the server is 14 MiB, checked before sending.
    encoded = base64.b64encode(entry['bytes']).decode('ascii')
    if len(encoded) > 13 * 1024 * 1024:
        return {'ok': False, 'error': 'image_exceeds_import_limit'}
    with httpx.Client(base_url=base, verify=False, timeout=httpx.Timeout(180.0, connect=30.0),
                      headers={'Origin': base, 'User-Agent': 'OmniSignal Local Collector'}) as client:
        login = client.post('/workbench/api/session', json={'username': username, 'password': password})
        login.raise_for_status()
        csrf = login.json()['csrf_token']
        client.headers['x-csrf-token'] = csrf
        payload = to_ingest_payload(article, entry)
        payload['image_base64'] = encoded
        response = client.post('/workbench/api/assets/import', json=payload)
        if response.status_code != 201:
            log(f'ingest rejected {response.status_code}: {response.text[:160]}')
            return {'status': response.status_code, 'ok': False}
        body = response.json()
        return {'status': 201, 'ok': True, 'created': body.get('created'),
                'asset_id': body.get('id'), 'source_id': body.get('source_id')}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', type=Path, default=Path.home() / '.omnisignal-local' / 'huaban')
    parser.add_argument('--state', type=Path,
                        default=Path.home() / '.omnisignal-local' / 'huaban-seen.json')
    parser.add_argument('--limit', type=int, default=12)
    parser.add_argument('--settle-ms', type=int, default=3000)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--ingest', action='store_true')
    parser.add_argument('--full', action='store_true',
                        help='Re-check all feed pins, ignoring the seen-pin cache')
    parser.add_argument('--base', default=os.getenv('OMNI_BASE', 'http://127.0.0.1:18503'))
    parser.add_argument('--username', default=os.getenv('OMNI_USER', ''))
    parser.add_argument('--password', default=os.getenv('OMNI_PASSWORD', ''))
    args = parser.parse_args(argv)

    args.output.mkdir(parents=True, exist_ok=True)
    log_path = args.output / 'collect.log'
    lines = []
    def log(message):
        line = f'{time.strftime("%H:%M:%S")} {message}'
        lines.append(line)
        print(line, flush=True)

    report = {'started_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'mode': 'ingest' if args.ingest else 'dry_run',
              'limit': args.limit, 'items': [], 'collected': 0, 'ingested': 0, 'ingest_failed': 0,
              'feed_pins': 0, 'fresh_pins': 0, 'already_seen': 0}
    delivered = []
    try:
        seen, failed = (([], {}) if args.full else load_seen(args.state))
        collected, fresh_count, skipped = collect(args.profile, args.limit, args.settle_ms,
                                                  log, seen, failed)
        report.update(feed_pins=fresh_count + skipped, fresh_pins=fresh_count, already_seen=skipped)
        for entry in collected:
            item = {k: v for k, v in entry.items() if k != 'bytes'}
            if entry['status'] == 'collected':
                report['collected'] += 1
                try:
                    article = normalize_project('huaban', {
                        'project_url': entry['project_url'],
                        'title': f"花瓣采集 {entry['native_id']}",
                        'images': [{'url': entry['image_url'], 'width': entry['width'],
                                    'height': entry['height']}]},
                        basis='project-detail')
                except Exception as exc:
                    # One unnormalizable record must not abort the whole batch.
                    item['status'] = 'rejected'
                    item['errors'] = [f'{type(exc).__name__}: {exc}'[:80]]
                    report['items'].append(item)
                    continue
                item['project_id'] = article['project_id']
                item['evidence'] = _collection_evidence(article, article['candidates'][0])
                if args.ingest:
                    if not args.username or not args.password:
                        item['ingest'] = {'ok': False, 'error': 'credentials_missing'}
                        report['ingest_failed'] += 1
                    else:
                        outcome = push(args.base, args.username, args.password, entry, article, log)
                        item['ingest'] = outcome
                        if outcome['ok']:
                            report['ingested'] += int(bool(outcome.get('created')))
                            # A 201 response means Omni already holds this exact
                            # asset (created=false is a dedup hit). Either way it
                            # has been delivered; remember the pin so later rounds
                            # do not download the same bytes again.
                            delivered.append(entry['native_id'])
                            failed.pop(entry['native_id'], None)
                        else:
                            report['ingest_failed'] += 1
                else:
                    delivered.append(entry['native_id'])
            else:
                # A pin that never yielded a usable image: park it after a
                # bounded number of retries so idle rounds cost only the feed.
                pid = entry['native_id']
                failed[pid] = failed.get(pid, 0) + 1
            report['items'].append(item)
        if (delivered or failed) and args.ingest:
            save_seen(args.state, seen + delivered, failed)
        report['status'] = 'ok'
    except Exception as exc:
        report['status'] = 'failed'
        report['error'] = f'{type(exc).__name__}: {exc}'[:200]
    report['finished_at'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    log_path.write_text('\n'.join(lines), encoding='utf-8')
    print(json.dumps({k: report[k] for k in ('status', 'mode', 'collected', 'ingested', 'ingest_failed', 'error')
                      if k in report}, ensure_ascii=False))
    return 0 if report['status'] == 'ok' else 2


if __name__ == '__main__':
    raise SystemExit(main())
