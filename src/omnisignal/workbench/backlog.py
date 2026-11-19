"""Read-only retained queue snapshot. No discovery, retries or receiver requests."""
from collections import Counter
from datetime import datetime, timezone
import json
import math
from statistics import median

from .store import asset_from_row, Conflict
from .analysis import job_matches_asset
from .review import fresh_review, validate_automated_quality
from .taxonomy import fresh_taxonomy
from .publication_use import library_recipient, permits_internal_delivery, target_delivered


def queue_age(jobs, now):
    """Age of currently queued attempts, not total asset age or model latency."""
    if jobs is None:
        return None
    ages = []
    invalid = future = 0
    for job in jobs:
        if job['status'] != 'queued':
            continue
        try:
            created = datetime.fromisoformat(job['created_at'].replace('Z', '+00:00'))
            if created.tzinfo is None:
                raise ValueError('timezone required')
            age = now - created.timestamp()
            if not math.isfinite(age):
                raise ValueError('invalid timestamp')
            if age < 0:
                future += 1
                continue
            ages.append(age)
        except (ValueError, TypeError, AttributeError, OverflowError, OSError):
            invalid += 1
    ages.sort()
    return {
        'count': len(ages) + invalid + future,
        'measured_count': len(ages),
        'invalid_timestamp_count': invalid,
        'future_timestamp_count': future,
        'oldest_seconds': round(ages[-1], 3) if ages else None,
        'median_seconds': round(median(ages), 3) if ages else None,
        'p95_seconds': round(ages[math.ceil(.95 * len(ages)) - 1], 3) if ages else None,
        'over_24h_count': sum(age >= 86400 for age in ages),
        'basis': '仅统计当前 queued 任务自入队以来的等待时长；P95 使用 nearest-rank。超时长不自动判失败或重试，缺失或未来时间单列。',
    }


def snapshot(store, *, editorial_config=None):
    now = store.clock()
    with store.db() as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        tasks = [dict(r) for r in db.execute('SELECT status,expires FROM collection_tasks')] if 'collection_tasks' in tables else None
        jobs = {r['id']: dict(r) for r in db.execute('SELECT * FROM analysis_jobs')} if 'analysis_jobs' in tables else None
        assets = [asset_from_row(r) for r in db.execute('SELECT * FROM assets')]
        states = Counter(t['status'] for t in tasks or [])
        job_states = Counter(j['status'] for j in (jobs or {}).values())
        # Current asset projection only: an old completed attempt is not current quality work.
        quality = 0
        unqueued = 0
        storage_inconsistent = 0
        publishable = 0 if editorial_config is not None else None
        recipient = library_recipient(editorial_config.get('publication_authorized')) if editorial_config else None
        for asset in assets:
            if asset.get('storage_consistency'):
                storage_inconsistent += 1
                continue
            if asset['status'] not in {'pending', 'accepted', 'supplemental'}:
                continue
            job = (jobs or {}).get(asset.get('analysis_job_id'))
            if job is None and asset.get('analysis_status', 'not_analyzed') == 'not_analyzed':
                unqueued += 1
            if job and job['status'] == 'completed' and asset['status'] == 'pending' and job_matches_asset(job, asset):
                quality += 1
            if editorial_config and asset['status'] == 'accepted' and asset.get('source_id') in editorial_config['source_ids']:
                try:
                    if asset.get('reviewed_analysis', {}).get('provenance') != 'model_automated_review':
                        continue
                    if recipient is not None:
                        if 'publication_target_deliveries' not in tables:
                            publishable = None
                            continue
                        if target_delivered(db, asset, recipient):
                            continue
                    elif asset.get('publication_status') == 'published':
                        continue
                    fresh_review(asset)
                    fresh_taxonomy(asset)
                    validate_automated_quality(db, asset)
                    if permits_internal_delivery(asset, editorial_config.get('publication_authorized')) and publishable is not None:
                        publishable += 1
                except (Conflict, KeyError, TypeError):
                    continue
        def metric(value, unit, basis):
            return {'count': value, 'unit': unit, 'basis': basis}
        metrics = {
            'download_waiting': metric(None if tasks is None else states['ready'] + states['claimed'], '任务', '已登记且等待下载；不包含尚未发现的图片'),
            'upload_waiting': metric(None if tasks is None else states['staged'], '任务', '已校验暂存，等待上传'),
            'upload_unknown': metric(None if tasks is None else states['reconciling'] + sum(t['status'] == 'uploading' and (t['expires'] is None or t['expires'] <= now) for t in tasks), '任务', '待对账或上传租约已过期；不自动重发'),
            'analysis_waiting': metric(None if jobs is None else job_states['queued'], '任务', '已正式入队；未排队素材另列'),
            'analysis_running': metric(None if jobs is None else job_states['running'], '任务', '账本标记运行中，可能含重启后等待租约对账的任务；不等于实际模型并发数'),
            'quality_waiting': metric(None if jobs is None else quality, '张', '当前版本分析完成、仍待处理的素材；不代表人工审核通过'),
            'publication_waiting': metric(publishable, '张', '当前自动发布范围内通过质量、版本和用途检查、尚未向目标出包；实际发布仍受开关和额度约束'),
            'receiver_waiting': metric(None, '张', '本地签名不等于 DeepFlare 接收；缺少本次接收端对账时保持未知'),
        }
        return {'schema_version': 'backlog-1', 'observed_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
                'metrics': metrics, 'collection_states': dict(states), 'analysis_states': dict(job_states),
                'analysis_unqueued_assets': unqueued,
                'analysis_queue_age': queue_age(None if jobs is None else jobs.values(), now),
                'storage_inconsistent_assets': storage_inconsistent,
                'analysis_remote_unknown': None if jobs is None else job_states['waiting_remote'],
                'scope': '当前保留任务库存，不是今日新增；不同单位不可相加。仅覆盖已接入统一账本的任务。',
                'health': 'single_snapshot_not_sustained_health'}
