import { useCallback, useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { statusKey, useStatusQuery } from './statusQueries';
import { ApiError, request } from './api';
import { collectorErrorLabel, collectorStatus, lastRunLabel, shanghaiTime, type CollectorState } from './localCollectorState';
import './localCollector.css';

const sources = [{ id: 'huaban', label: '花瓣' }, { id: 'zcool', label: '站酷' }, { id: 'behance', label: 'Behance' }];
const pollMilliseconds = 15_000;

function SourceCollector({ source, label, canEdit, revision, onState }: {
  source: string; label: string; canEdit: boolean; revision: number;
  onState: (source: string, state: CollectorState) => void;
}) {
  const path = `/local-agent/${source}`;
  const client = useQueryClient();
  const [actionError, setActionError] = useState('');
  const [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState<string | null>(null);
  const saving = useRef(false);
  const { data, error: readError, refetch, isError: stale } = useStatusQuery<CollectorState>(path, {
    revision, interval: pollMilliseconds, refreshWhenVisible: true, enabled: !busy,
  });
  const state = data ?? null;
  const missing = readError instanceof ApiError && readError.status === 404;
  const unsupported = missing || Boolean(state && state.protocol_version !== 2);
  const error = actionError || (missing ? '当前服务还没有接入这个来源。' : stale ? '状态暂时无法更新，请稍后重试；以下为最近读取的记录。' : '');
  const intervalDraft = draft ?? String(state?.interval_minutes ?? 10);
  const dirty = draft !== null;
  useEffect(() => { if (state) onState(source, state); }, [onState, source, state]);

  async function control(patch: Record<string, unknown>, resetDraft = false) {
    if (!state || saving.current || unsupported || stale) return;
    saving.current = true; setBusy(true); setActionError('');
    try {
      const key = statusKey(path, revision);
      await client.cancelQueries({ queryKey: key, exact: true });
      const next = await request<CollectorState>(path + '/control', 'POST', { ...patch, expected_revision: state.revision });
      client.setQueryData(key, next);
      if (resetDraft) setDraft(null);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        await refetch();
        setActionError('设置已在别处更新，已重新读取。请核对后再操作。');
      } else setActionError((e as Error).message);
    } finally {
      saving.current = false; setBusy(false);
    }
  }

  const interval = Number(intervalDraft);
  const validInterval = intervalDraft.trim() !== '' && Number.isInteger(interval) && interval >= 1 && interval <= 1440;
  const view = collectorStatus(state);
  const active = state?.active_run && view.running ? state.active_run : null;
  const run = state?.last_run;
  const controlsDisabled = busy || !state || unsupported || stale;
  const stats = [
    ['新增入库', active?.ingested ?? run?.ingested],
    ['重复跳过', active?.duplicates ?? run?.duplicates],
    ['处理失败', active ? undefined : run?.ingest_failed],
  ] as const;

  return <article className="source-collector" aria-labelledby={`collector-${source}-title`}>
    <div className="source-collector-heading">
      <h3 id={`collector-${source}-title`}>{label}</h3>
      {canEdit ? <label className="source-collector-switch">
        <input type="checkbox" role="switch" aria-label={`${label}自动采集`} checked={state?.enabled ?? false}
          disabled={controlsDisabled} onChange={() => void control({ enabled: !state?.enabled })} />
        <span>{state?.enabled ? '已开启' : '已暂停'}</span>
      </label> : <span className="muted">{state?.enabled ? '已开启' : '已暂停'}</span>}
    </div>
    <div className={`source-collector-status ${view.attention || unsupported ? 'attention' : ''}`} role="status">
      <strong>{unsupported ? '尚未接入新执行器' : view.label}</strong>
      <p>{unsupported ? '服务升级并连接执行器后，可在这里管理采集。' : view.detail}</p>
    </div>
    <p className="source-collector-seen">执行器最近连接：{shanghaiTime(state?.last_seen_at)}</p>
    <p className="source-collector-seen">最近新增图片：{shanghaiTime(state?.last_new_receipt_at)}
      {typeof run?.metrics?.preupload_holds === 'number' && run.metrics.preupload_holds > 0 && ` · 上传前隔离 ${run.metrics.preupload_holds} 张`}
      {state?.waiting_reason === 'not_due' && typeof state.retry_after_seconds === 'number' && ` · 约 ${Math.ceil(state.retry_after_seconds / 60)} 分钟后检查`}
    </p>
    {error && <p className="daily-pilot-warning" role="alert">{error} <button type="button" className="text-button" onClick={() => { setActionError(''); void refetch(); }}>刷新状态</button></p>}
    <div className="source-collector-run">
      <span className="eyebrow">{active ? '当前任务' : '最近一轮'}</span>
      <strong>{active ? '正在采集' : lastRunLabel(run)}</strong>
      <time>{shanghaiTime(active?.started_at ?? run?.finished_at ?? run?.reported_at)}</time>
    </div>
    <dl className="source-collector-counts" aria-label={`${label}${active ? '当前' : '最近'}采集结果`}>
      {stats.map(([title, value]) => <div key={title}><dt>{title}</dt><dd>{typeof value === 'number' ? value : '—'}</dd></div>)}
    </dl>
    {run?.error && <p className="daily-pilot-warning">上轮原因：{collectorErrorLabel(run.error)}</p>}
    {state?.quota?.source_target != null && <p className="daily-pilot-note">本站今日剩余 {state.quota.source_remaining ?? '—'} / {state.quota.source_target} 张</p>}
    {canEdit && <div className="source-collector-controls">
      <div className="source-collector-interval">
        <label htmlFor={`collector-${source}-interval`}>检查间隔（分钟）</label>
        <div><input id={`collector-${source}-interval`} aria-label={`${label}检查间隔（分钟）`} type="number" min={1} max={1440}
          value={intervalDraft} disabled={controlsDisabled}
          aria-invalid={dirty && !validInterval}
          onChange={e => setDraft(e.target.value)} />
          <button type="button" className="button small secondary" disabled={controlsDisabled || !dirty || !validInterval}
            onClick={() => void control({ interval_minutes: interval }, true)}>保存</button></div>
        {dirty && !validInterval && <small role="alert">请输入 1–1440 的整数。</small>}
      </div>
      <button type="button" className="button small primary" aria-label={`${label}运行一次`}
        disabled={controlsDisabled || !state?.enabled || !state.executor_connected || view.running || state.run_now || view.quotaExhausted}
        onClick={() => void control({ action: 'run_now' })}>
        {state?.run_now ? '已提交，等待领取' : view.running ? '采集中' : '运行一次'}
      </button>
    </div>}
  </article>;
}

export default function LocalCollector({ canEdit, revision }: { canEdit: boolean; revision: number }) {
  const [quota, setQuota] = useState<CollectorState['quota']>();
  // Each response carries the shared total. Do not sum the sources or retain
  // yesterday's maximum when one source is unavailable after midnight.
  const onState = useCallback((_source: string, state: CollectorState) => { if (state.quota) setQuota(state.quota); }, []);
  return <section className="daily-pilot local-collectors" aria-labelledby="local-collector-title">
    <div className="daily-pilot-heading">
      <div><h2 id="local-collector-title">自动采集</h2>
        <p className="daily-pilot-schedule">在这里管理花瓣、站酷与 Behance。采集由已接入的电脑执行，电脑和网络需保持在线。</p></div>
      {quota && <span className="daily-pilot-state">全来源今日新增 {quota.used} / {quota.target || '不限'} 张</span>}
    </div>
    <div className="source-collectors-grid">
      {sources.map(source => <SourceCollector key={source.id} source={source.id} label={source.label} canEdit={canEdit} revision={revision} onState={onState} />)}
    </div>
    <p className="daily-pilot-note">新增入库与重复数由服务器确认，失败数为执行器回报。时间按北京时间显示；页面可见时每 15 秒更新。暂停后不再领取新任务，已发出的请求可能稍后结束。</p>
  </section>;
}
