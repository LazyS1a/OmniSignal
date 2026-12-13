import { useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { statusKey, useStatusQuery } from './statusQueries';
import { request, dateLabel } from './api';
import Projects from './Projects';
import EmergenceRuns from './EmergenceRuns';
import Backlog from './Backlog';
import ResourceDecisions from './ResourceDecisions';
import './Operations.css';

type Stage = 'collection' | 'analysis' | 'release';
type Runtime = { state: string; reason?: string; active: number | null; observed_revision?: number | null; observed_at?: string | number | null };
type Snapshot = {
 config: { revision: number; stages: Record<Stage, { paused: boolean }> };
 runtime: Record<Stage, Runtime>;
 resources: { memory_basis?: string; memory_limit_bytes?: number | null; memory_used_bytes?: number | null; memory_available_bytes?: number | null; disk_free_bytes?: number | null; cpu_percent?: number | null; protection_reason?: string | null; pressure_reason?: string | null; decode_slots?: number };
 release_policy: { enabled: boolean | null; auto_publish: boolean | null };
 events: Array<{ at?: string | number; actor?: string; reason?: string; revision?: number; changes?: Record<string, boolean> }>;
 limits_note: string; recovery_note: string;
};
const states: Record<string, string> = { running: '允许领取', pausing: '正在暂停', paused: '已暂停新任务', blocked: '已阻塞', unknown: '等待执行器确认', idle: '当前空闲', unconfirmed: '等待执行器确认', draining: '正在收尾' };
const stages: Array<{ id: string; title: string; gate?: Stage; note: string }> = [
 { id: 'discovery', title: '来源发现', gate: 'collection', note: '与图片采集共用开关；来源自身的暂停、限速和退避仍然有效。' },
 { id: 'collection', title: '图片采集', gate: 'collection', note: '停止新下载。已下载图片、在途上传和回执保留，逐来源确认执行状态。' },
 { id: 'validation', title: '图片校验', note: '必经步骤。重型解码共享一个名额，资源不足时等待，不跳过校验。' },
 { id: 'storage', title: '图片入库与对账', note: '安全收尾始终保留；已发出的上传先核对回执，不重复扣额度。' },
 { id: 'analysis', title: 'AI 分析', gate: 'analysis', note: '停止新模型请求。在途付费请求和已保存结果继续收尾，不自动重试未知请求。' },
 { id: 'quality', title: '质量复核', note: '沿用现有复核规则。模型完成不等于人工审核完成。' },
 { id: 'release', title: '签名发布', gate: 'release', note: '控制新发布批次；原自动发布策略独立生效，恢复开关不会替你开启它。' },
 { id: 'delivery', title: 'DeepFlare 接收', note: '独立消费端。以实际接收回执为准，本页不控制 DeepFlare 的运行速度。' },
];
const reasons: Record<string, string> = { memory_headroom_low: '内存恢复余量不足', disk_headroom_low: '磁盘余量不足', resource_recovery_cooldown: '资源恢复观察中', memory_observation_unknown: '内存预算待核验', protection_state_unwritable: '资源保护记录暂不可写', memory_pressure: '内存余量不足', disk_pressure: '磁盘余量不足', recovery_cooldown: '资源恢复观察中', resource_unknown: '资源信息待核验', decode_busy: '图片处理名额正在使用', memory_unavailable: '内存信息待核验' };
function bytes(v?: number | null) { return v == null ? '待核验' : v >= 1024 ** 3 ? `${(v / 1024 ** 3).toFixed(2)} GiB` : `${Math.round(v / 1024 ** 2)} MiB`; }
export default function Operations({ isAdmin, canVerify }: { isAdmin: boolean; canVerify: boolean }) {
 const [section, setSection] = useState<'runtime' | 'verification' | 'emergence'>('runtime');
 return <>
  {canVerify && <nav className="filter-tabs ops-nav" aria-label="运行控制栏目">
   {([['runtime', '运行状态'], ['verification', '来源与交付核验'], ['emergence', '涌现任务']] as const).map(([id, name]) =>
    <button key={id} className={section === id ? 'active' : ''} aria-current={section === id ? 'page' : undefined} onClick={() => setSection(id)}>{name}</button>)}
  </nav>}
  {canVerify && section === 'verification' ? <Projects /> : canVerify && section === 'emergence' ? <EmergenceRuns /> : <RuntimeControls isAdmin={isAdmin} />}
 </>;
}

function RuntimeControls({ isAdmin }: { isAdmin: boolean }) {
 const [actionError, setError] = useState(''), [busy, setBusy] = useState(false), [reason, setReason] = useState(''), [notice, setNotice] = useState('');
 const client = useQueryClient(), saving = useRef(false);
 const { data, error: readError, refetch: load } = useStatusQuery<Snapshot>('/operations', { interval: 10000, enabled: !busy });
 const error = actionError || readError?.message;
 async function change(changes: Partial<Record<Stage, boolean>>) {
  if (!data || saving.current || !reason.trim()) return;
  saving.current = true; setBusy(true); setNotice(''); setError('');
  try {
   await client.cancelQueries({ queryKey: statusKey('/operations'), exact: true });
   const next = await request<Snapshot>('/operations', 'PUT', { changes, expected_revision: data.config.revision, reason: reason.trim() });
   client.setQueryData(statusKey('/operations'), next);
   setNotice('设置已保存，实际生效状态以执行器确认结果为准。'); setReason('');
  } catch (e) { await load(); setError((e as Error).message); }
  finally { saving.current = false; setBusy(false); }
 }
 const protection = data?.resources.protection_reason || data?.resources.pressure_reason;
 return <section className="operations" aria-labelledby="operations-title">
  <div className="ops-heading"><div><p className="eyebrow">OMNI / OPERATIONS</p><h1 id="operations-title">运行控制中心</h1><p>决定是否接新任务，随时查看收尾与资源状态。</p></div><button className="button secondary" disabled={busy} onClick={() => { setError(''); void load(); }}>刷新状态</button></div>
  {error && <p role="alert" className="error-box">{error} 已有快照可能过期。</p>}
  {notice && <p role="status" className="notice">{notice}</p>}
  {!data ? <p aria-busy="true">正在读取运行状态…</p> : <>
   <div className="ops-resources"><div><span>{data.resources.memory_basis === 'windows_host' ? '本机内存使用 / 总量' : '容器内存使用 / 上限'}</span><strong>{bytes(data.resources.memory_used_bytes)} / {bytes(data.resources.memory_limit_bytes)}</strong></div><div><span>{data.resources.memory_basis === 'windows_host' ? '本机内存余量' : '容器内存余量'}</span><strong>{bytes(data.resources.memory_available_bytes)}</strong></div><div><span>数据盘可用空间</span><strong>{bytes(data.resources.disk_free_bytes)}</strong></div><div><span>图片处理名额</span><strong>{data.resources.decode_slots ?? '待核验'} 路</strong></div></div>
   <p className="notice">{protection ? `资源保护：${reasons[protection] || protection}。` : '资源快照已读取；实际处理前还会重新检查。'} 分析活动数来自任务账本。CPU、历史 OOM 和重启统计尚未接入本页，不能据此认定没有资源故障。</p>
   <div className="ops-control"><p>{data.recovery_note}</p>{isAdmin ? <><label htmlFor="ops-reason">操作原因<input id="ops-reason" value={reason} maxLength={500} onChange={e => setReason(e.target.value)} placeholder="例如：先消化分析积压，暂停新采集" /></label><button className="button secondary" disabled={busy || !reason.trim()} onClick={() => void change({ collection: true, analysis: true, release: true })}>安全暂停新任务</button><small>恢复时逐环节操作，原有计划与发布策略继续生效。</small></> : <p>当前为只读查看。运行控制需要管理员权限。</p>}</div>
   <div className="ops-stages">{stages.map(stage => { const runtime = stage.gate ? data.runtime[stage.gate] : null, paused = stage.gate ? data.config.stages[stage.gate].paused : null; return <article key={stage.id} className="ops-stage"><div className="ops-stage-head"><h2>{stage.title}</h2><span>{runtime ? (states[runtime.state] || runtime.state) : stage.id === 'delivery' ? '独立接收端' : '保留现有规则'}</span></div>{runtime && <dl><div><dt>设置</dt><dd>{paused ? '暂停新任务' : '允许新任务'}</dd></div><div><dt>已知活动任务</dt><dd>{runtime.active ?? '未知'}</dd></div><div><dt>确认版本</dt><dd>{runtime.observed_revision ?? '尚未确认'} / {data.config.revision}</dd></div></dl>}<p>{stage.note}</p>{stage.id === 'release' && <p className="ops-policy">原自动发布策略：{data.release_policy.auto_publish === null ? '待核验' : data.release_policy.auto_publish ? '开启' : '暂停'}</p>}{isAdmin && stage.gate && stage.id !== 'discovery' && <button className="button secondary" disabled={busy || !reason.trim()} onClick={() => void change({ [stage.gate!]: !paused })}>{paused ? '恢复新任务' : '暂停新任务'}</button>}</article>; })}</div>
   <p className="muted">{data.limits_note}</p><ResourceDecisions isAdmin={isAdmin} /><Backlog />
   <section className="ops-events"><h2>控制操作记录</h2><p className="muted">仅显示真实控制事件，不以此替代业务任务时间线。</p>{data.events.length ? <ul>{data.events.map((event, i) => <li key={`${event.revision}-${i}`}><strong>配置 {event.revision ?? '—'}</strong><span>{event.at == null ? '时间待核验' : dateLabel(typeof event.at === 'number' ? new Date(event.at * 1000).toISOString() : event.at)} · {event.actor || '系统'}</span><p>{event.reason}</p></li>)}</ul> : <p>尚无控制操作记录。</p>}</section>
  </>}
 </section>;
}
