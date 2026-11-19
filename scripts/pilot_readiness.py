"""Read-only pilot inventory and search observations. No AI or business writes.

Credentials are read from explicit local files. Reports belong in ignored private
artifacts, never in a public repository. Only ordinary login uses POST.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import http.cookiejar
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_BYTES = 8 * 1024 * 1024
AUTH_PATHS = {'/workbench/api/session', '/api/auth/callback/password'}


class ProbeError(Exception):
    """Fixed diagnostic codes only; never include raw responses or credentials."""


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def require(condition, code):
    if not condition:
        raise ProbeError(code)


def pick(value, names):
    return {name: value.get(name) for name in names}


def account(path, nova=False):
    result = {}
    aliases = {'账号': 'email', '密码': 'password'} if nova else {}
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        match = re.match(r'^\s*(username|password|email|账号|密码)\s*[:：]\s*(.*?)\s*$', line)
        if match:
            result[aliases.get(match[1], match[1])] = match[2]
    wanted = {'email', 'password'} if nova else {'username', 'password'}
    require(all(result.get(key) for key in wanted), 'ACCOUNT_FORMAT_INVALID')
    return {key: result[key] for key in wanted}


class Client:
    def __init__(self, origin):
        parts = urllib.parse.urlsplit(origin)
        require(parts.scheme in {'http', 'https'} and parts.hostname and
                not parts.username and not parts.password and not parts.query and
                not parts.fragment and parts.path in ('', '/'), 'ORIGIN_INVALID')
        require(parts.scheme == 'https' or parts.hostname in {'127.0.0.1', 'localhost', '::1'},
                'HTTP_REQUIRES_LOOPBACK')
        self.origin = origin.rstrip('/')
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        handlers = [urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect()]
        if parts.hostname in {'127.0.0.1', 'localhost', '::1'}:
            handlers.append(urllib.request.ProxyHandler({}))
        self.opener = urllib.request.build_opener(*handlers)

    def request(self, path, body=None, form=False, expected=(200,)):
        require(path.startswith('/') and not path.startswith('//') and '\\' not in path,
                'REQUEST_PATH_INVALID')
        method = 'GET' if body is None else 'POST'
        require(method == 'GET' or path in AUTH_PATHS, 'BUSINESS_WRITE_FORBIDDEN')
        headers = {'Accept': 'application/json', 'Cache-Control': 'no-cache',
                   'Origin': self.origin, 'User-Agent': 'Omni-Pilot-Readiness/1.0'}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/x-www-form-urlencoded' if form else 'application/json'
            data = (urllib.parse.urlencode(body) if form else json.dumps(body)).encode()
        for attempt in range(2 if method == 'GET' else 1):
            try:
                response = self.opener.open(urllib.request.Request(
                    self.origin + path, data=data, headers=headers, method=method), timeout=25)
                break
            except urllib.error.HTTPError as error:
                response = error
                break
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
                if method != 'GET' or attempt == 1:
                    raise ProbeError('NETWORK_UNAVAILABLE') from None
                time.sleep(1)
        with response:
            require(response.status in expected, 'HTTP_' + str(response.status))
            if 300 <= response.status < 400:
                redirect = urllib.parse.urlsplit(urllib.parse.urljoin(self.origin, response.headers.get('Location', '')))
                require((redirect.scheme, redirect.netloc) ==
                        (urllib.parse.urlsplit(self.origin).scheme, urllib.parse.urlsplit(self.origin).netloc),
                        'CROSS_ORIGIN_REDIRECT_REJECTED')
                return {}
            raw = response.read(MAX_BYTES + 1)
            require(len(raw) <= MAX_BYTES, 'RESPONSE_TOO_LARGE')
            try:
                value = json.loads(raw)
            except (ValueError, UnicodeError):
                raise ProbeError('INVALID_JSON') from None
            require(isinstance(value, dict), 'INVALID_RESPONSE_SHAPE')
            return value

    def login_omni(self, path):
        self.request('/workbench/api/session', account(path))

    def login_nova(self, path, workspace_id):
        csrf = self.request('/api/auth/csrf')
        self.request('/api/auth/callback/password', {
            **account(path, nova=True), 'csrfToken': csrf['csrfToken'],
            'callbackUrl': self.origin + '/studio'}, form=True, expected=(200, 302, 303))
        session = self.request('/api/workbench/session')
        require(any(w.get('id') == workspace_id for w in session.get('workspaces', [])),
                'WORKSPACE_NOT_ACCESSIBLE')


def canonical_url(value):
    try:
        u = urllib.parse.urlsplit(value or '')
        if u.scheme not in {'http', 'https'} or not u.hostname or u.username or u.password:
            return ''
        # Query strings can contain signed access parameters. Do not persist them.
        return urllib.parse.urlunsplit((u.scheme, u.netloc.lower(), u.path, '', ''))
    except ValueError:
        return ''


def collect_omni(client, fixture_ids):
    before = utcnow()
    settings = client.request('/workbench/api/settings')
    plans = client.request('/workbench/api/plans')
    rows, total = [], None
    for page in range(1, 101):
        result = client.request('/workbench/api/assets?' + urllib.parse.urlencode(
            {'status': 'all', 'page_size': 60, 'page': page}))
        require(total is None or total == result['total'], 'ASSET_LIST_CHANGED_RETRY_SNAPSHOT')
        total = result['total']
        rows.extend(result['items'])
        if len(rows) >= total:
            break
        require(result['items'], 'ASSET_PAGINATION_INCOMPLETE')
    require(len(rows) == total and len({a['id'] for a in rows}) == total, 'ASSET_PAGINATION_INCOMPLETE')
    assets = []
    for row in rows:
        item = pick(row, ('id', 'title', 'brand', 'source_id', 'project_id', 'kind', 'purposes',
                         'width', 'height', 'sha256', 'status', 'revision', 'analysis_status',
                         'reviewed_analysis_status', 'publication_status', 'publication_version'))
        item['source_url'] = canonical_url(row.get('source_url'))
        item['permissions'] = pick(row.get('permissions', {}), ('display', 'analysis', 'export', 'generation'))
        item['technical_fixture'] = row['id'] in fixture_ids
        item['business_approval'] = 'not_recorded'
        assets.append(item)
    releases = client.request('/workbench/api/releases')['items']
    health = client.request('/health/ready')
    require(isinstance(health.get('status'), str), 'HEALTH_RESPONSE_INCOMPLETE')
    return {'observed_at': before, 'ready': health['status'] == 'ready',
            'worker': pick(settings.get('worker', {}), ('status', 'heartbeat', 'enabled')),
            'analysis': pick(settings.get('model', {}), ('configured', 'status', 'request_limit', 'used', 'backend', 'model')),
            'publishing': pick(settings.get('publishing', {}), ('configured', 'receipt_status')),
            'plans': [pick(p, ('id', 'name', 'source_id', 'enabled', 'revision', 'active_run', 'last_run_at', 'next_run_at')) for p in plans['items']],
            'assets': assets,
            'releases': [pick(r, ('version', 'release_id', 'sequence', 'status', 'manifest_sha256',
                                  'withdrawal_sha256', 'receipt_status')) for r in releases],
            'finished_at': utcnow()}


def validate_queries(document):
    require(document.get('schema_version') == 1 and isinstance(document.get('queries'), list), 'QUERY_SCHEMA_INVALID')
    rows = document['queries']
    require(len(rows) == 20 and len({r['query_id'] for r in rows}) == 20, 'TWENTY_UNIQUE_QUERIES_REQUIRED')
    for row in rows:
        require(isinstance(row.get('search_query'), str) and 0 < len(row['search_query']) <= 200,
                'SEARCH_QUERY_INVALID')
        require(row.get('evaluation_status') == 'awaiting_material' and row.get('gold_case_ids') == [],
                'PREPARATION_REQUIRES_UNJUDGED_QUERIES')
        require(type(row.get('search_query_ready')) is bool, 'QUERY_READINESS_REQUIRED')
    return rows


def collect_nova(client, workspace, queries, fixture_ids):
    root = '/api/workspaces/' + urllib.parse.quote(workspace, safe='') + '/inspiration'
    listing = client.request(root)
    observations = []
    for query in queries:
        if not query['search_query_ready']:
            observations.append({'query_id': query['query_id'], 'search_query': query['search_query'],
                                 'executed': False, 'evaluation_status': 'awaiting_material', 'business_score': None})
            continue
        started = time.monotonic()
        found = client.request(root + '?' + urllib.parse.urlencode({'q': query['search_query']}))
        require(found.get('activeRelease') == listing.get('activeRelease') and
                found.get('withdrawalSequence') == listing.get('withdrawalSequence'),
                'NOVA_VERSION_CHANGED_RETRY_SNAPSHOT')
        observations.append({'query_id': query['query_id'], 'search_query': query['search_query'], 'executed': True,
            'duration_ms': round((time.monotonic() - started) * 1000),
            'result_ids': [c['caseId'] for c in found['cases']],
            'nonfixture_result_count': sum(c['caseId'] not in fixture_ids for c in found['cases']),
            'release_id': (found.get('activeRelease') or {}).get('id'),
            'evaluation_status': 'awaiting_material', 'business_score': None})
    after = client.request(root)
    require(after.get('activeRelease') == listing.get('activeRelease') and
            after.get('withdrawalSequence') == listing.get('withdrawalSequence'),
            'NOVA_VERSION_CHANGED_RETRY_SNAPSHOT')
    return {**pick(after, ('enabled', 'syncConfigured', 'activeRelease', 'caseCount',
                          'withdrawalSequence', 'lastSyncAt', 'searchMode')),
            'observed_at': utcnow(), 'error_present': bool(after['error']) if 'error' in after else None,
            'cases': [pick(c, ('caseId', 'revision', 'title', 'analysisAllowed', 'tags')) for c in after['cases']],
            'search_observations': observations}


def age_seconds(value, now):
    try:
        at = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if at.tzinfo is None:
            return None
        age = (now - at).total_seconds()
        return age if age >= -60 else None
    except (ValueError, TypeError, AttributeError):
        return None


def assess(snapshot):
    omni, nova = snapshot.get('omni', {}), snapshot.get('nova', {})
    releases = omni.get('releases', [])
    published = max((r for r in releases if r['status'] == 'published'), key=lambda r: r['sequence'], default=None)
    withdrawn = max((r for r in releases if r['status'] == 'withdrawn'), key=lambda r: r['sequence'], default=None)
    active = nova.get('activeRelease') or {}
    now = datetime.fromisoformat(snapshot['finished_at'])
    age = age_seconds(nova.get('lastSyncAt'), now)
    version_match = (active.get('id') == published['release_id'] and active.get('sequence') == published['sequence']) if published and active else None
    withdrawal_match = (nova['withdrawalSequence'] == withdrawn['sequence']) if withdrawn and type(nova.get('withdrawalSequence')) is int else None
    assets = omni.get('assets', [])
    ordinary = [a for a in assets if not a['technical_fixture']]
    groups = {((a.get('source_id') or ''), (a.get('project_id') or a.get('source_url') or a['id'])) for a in ordinary}
    quota = omni.get('analysis', {})
    used, limit = quota.get('used'), quota.get('request_limit')
    has_assets = 'assets' in omni
    worker = omni.get('worker', {})
    result = {'omni_ready': omni.get('ready'),
            'worker_healthy': (worker['status'] == 'healthy' and worker['enabled'] is True) if worker.get('status') is not None and type(worker.get('enabled')) is bool else None,
            'nova_configured': (nova.get('enabled') is True and nova.get('syncConfigured') is True) if 'enabled' in nova and 'syncConfigured' in nova else None,
            'release_id_and_sequence_match': version_match,
            'withdrawal_sequence_match': withdrawal_match,
            'manifest_hash_match': None, 'withdrawal_hash_match': None,
            'independent_withdrawal_check_freshness': None,
            'sync_fresh_within_15_minutes': (age is not None and age <= 900) if nova else None,
            'sync_age_seconds': round(age) if age is not None else None,
            'sync_error_present': nova.get('error_present'),
            'sync_without_reported_error': not nova['error_present'] if type(nova.get('error_present')) is bool else None,
            'asset_count': len(assets) if has_assets else None,
            'fixture_count': len(assets) - len(ordinary) if has_assets else None,
            'candidate_image_count': len(ordinary) if has_assets else None,
            'candidate_source_group_count': len(groups) if has_assets else None,
            'candidate_status_counts': dict(Counter(a['status'] for a in ordinary)),
            'candidate_source_counts': dict(Counter(a.get('source_id') or 'unknown' for a in ordinary)),
            'candidate_permission_pending_count': sum(any(a['permissions'].get(k) != 'allowed' for k in ('display', 'export')) for a in ordinary) if has_assets else None,
            'formal_business_cases_verified': 0,
            'analysis_remaining': max(0, limit - used) if isinstance(limit, int) and isinstance(used, int) else None,
            'additional_model_calls': 0, 'business_acceptance': 'awaiting_material_and_reviewer',
            'continuous_observation_days_verified': 0}
    required = ('omni_ready', 'worker_healthy', 'nova_configured', 'release_id_and_sequence_match',
                'withdrawal_sequence_match', 'sync_fresh_within_15_minutes', 'sync_without_reported_error')
    result['technical_observation'] = ('degraded' if any(result[k] is False for k in required) else
                                       'partial' if any(result[k] is None for k in required) else 'version_checks_passed')
    return result


def csv_cell(value):
    text = '' if value is None else str(value)
    return "'" + text if text.startswith(('\t', '\r', '\n')) or text.lstrip().startswith(('=', '+', '-', '@')) else text


def write_reports(snapshot, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    status = assess(snapshot)
    (directory / 'snapshot.json').write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
    (directory / 'readiness.json').write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding='utf-8')
    columns = ['id', 'title', 'kind', 'source_id', 'source_url', 'source_group', 'revision', 'status',
               'display', 'analysis', 'export', 'reviewed_analysis_status', 'publication_status',
               'technical_fixture', 'business_approval', 'reviewer', 'rights_basis', 'proposed_tags', 'decision']
    with (directory / '素材台账.csv').open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for asset in snapshot.get('omni', {}).get('assets', []):
            row = {**pick(asset, columns), **asset['permissions'],
                   'source_group': asset.get('project_id') or asset.get('source_url') or asset['id'],
                   'reviewer': '', 'rights_basis': '', 'proposed_tags': '',
                   'decision': 'technical_fixture_only' if asset['technical_fixture'] else 'awaiting_business_review'}
            writer.writerow({k: csv_cell(row.get(k)) for k in columns})
    (directory / '检索观察.json').write_text(json.dumps(snapshot.get('nova', {}).get('search_observations', []),
                                                    ensure_ascii=False, indent=2), encoding='utf-8')
    mark = lambda value: '通过' if value is True else '未通过' if value is False else '未核验'
    number = lambda value: '未取得' if value is None else str(value)
    checks = [('Omni 服务就绪', 'omni_ready'), ('采集执行器', 'worker_healthy'),
              ('Novart 接入配置', 'nova_configured'), ('两端发布版本与序号', 'release_id_and_sequence_match'),
              ('撤回序号', 'withdrawal_sequence_match'), ('最近 15 分钟内同步', 'sync_fresh_within_15_minutes'),
              ('同步无已报告错误', 'sync_without_reported_error'),
              ('发布包摘要独立比对', 'manifest_hash_match'), ('撤回摘要独立比对', 'withdrawal_hash_match')]
    lines = ['# 试点只读状态报告', '', '观测时间（UTC）：' + snapshot['finished_at'], '',
             '本文件是一次观测快照，不能当作实时监控或连续运行验收。普通登录会创建会话，业务数据只读；未调用模型。', '',
             '| 检查 | 结果 |', '|---|---|']
    lines += ['| ' + label + ' | ' + mark(status[key]) + ' |' for label, key in checks]
    lines += ['', f"素材数：{number(status['asset_count'])}；技术 TEST：{number(status['fixture_count'])}；其余候选：{number(status['candidate_image_count'])}。",
              f"按现有项目ID或来源页暂分 {number(status['candidate_source_group_count'])} 组；未经人工合并确认，不计为独立商业案例。",
              f"正式业务验收案例 0 个；展示/导出用途待确认候选数：{number(status['candidate_permission_pending_count'])}。",
              f"本次新增模型调用 0；当前 Omni 图片分析剩余次数：{number(status['analysis_remaining'])}（UTC 日配额，不是公司账户余额）。", '',
              '## 评测边界', '', '20 道题中仅对 search_query_ready=true 的题执行关键词检索观察，其他题等待绑定素材。金标准案例和人工相关性判断未就绪，业务分数为空。返回 TEST 图或没有结果都不能计为业务通过。', '',
              '## 同步证据边界', '',
              '页面接口未暴露 manifestHash、withdrawalHash 和独立撤回检查时间。版本匹配不能替代摘要比对；完整核验须使用授权后台只读证据。', '',
              '## 下一步', '', '等待自有或用途已确认素材及审核人；补齐台账后做正式内容与设计需求评测。连续运行观察和恢复演练另行留证。']
    errors = snapshot.get('errors', {})
    if errors:
        lines += ['', '## 本次未完成的检查', ''] + [f'- {k}: {v}' for k, v in errors.items()]
    (directory / '状态报告.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--omni-url', required=True)
    parser.add_argument('--omni-account-file', type=Path, required=True)
    parser.add_argument('--nova-url', required=True)
    parser.add_argument('--nova-account-file', type=Path, required=True)
    parser.add_argument('--workspace-id', required=True)
    parser.add_argument('--queries', type=Path, required=True)
    parser.add_argument('--fixture-ids', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True, help='New private directory; never overwritten')
    args = parser.parse_args()
    try:
        queries = validate_queries(json.loads(args.queries.read_text(encoding='utf-8')))
        fixture_ids = set(json.loads(args.fixture_ids.read_text(encoding='utf-8'))['case_ids'])
        require(not args.output_dir.exists(), 'OUTPUT_DIRECTORY_ALREADY_EXISTS')
        snapshot = {'schema_version': 1, 'started_at': utcnow(), 'errors': {}}
        for name in ('omni', 'nova'):
            try:
                client = Client(getattr(args, name + '_url'))
                if name == 'omni':
                    client.login_omni(args.omni_account_file)
                    snapshot[name] = collect_omni(client, fixture_ids)
                else:
                    client.login_nova(args.nova_account_file, args.workspace_id)
                    snapshot[name] = collect_nova(client, args.workspace_id, queries, fixture_ids)
            except ProbeError as error:
                snapshot['errors'][name] = str(error)
            except Exception:
                snapshot['errors'][name] = 'LOCAL_OR_RESPONSE_ERROR'
        snapshot['finished_at'] = utcnow()
        status = write_reports(snapshot, args.output_dir)
        print(json.dumps({'report_written': True, 'read_only': True,
                          'error_components': list(snapshot['errors']),
                          'technical_observation': status['technical_observation'],
                          'version_match': status['release_id_and_sequence_match'],
                          'candidate_images': status['candidate_image_count'],
                          'additional_model_calls': 0}))
        return 2 if snapshot['errors'] else 1 if status['technical_observation'] != 'version_checks_passed' else 0
    except ProbeError as error:
        print(json.dumps({'error': str(error)}))
        return 2
    except Exception:
        print(json.dumps({'error': 'LOCAL_CONFIGURATION_ERROR'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
