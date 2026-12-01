import { useQueryClient } from '@tanstack/react-query';
import { statusKey, useStatusQuery } from './statusQueries';
import { useEffect, useRef, useState } from 'react';
import { dateLabel, request } from './api';
import './ResourceDecisions.css';

type Mode = 'balanced' | 'throughput' | 'resource_saver' | 'maintenance';
type Config = {
 revision: number; enabled: boolean; mode: Mode; desired: { analysis_max_inflight: number };
 maintenance?: { maintenance_id: string; previous_mode: Mode } | null;
 maintenance_exit?: { manual_configuration_changed: boolean };
};
type Observation = {
 quality?: string; quality_reason?: string; observed_at?: number; valid_until?: number;
 cpu_utilization_of_quota?: number | null; cpu_quota_cores?: number | null;
 memory_current_bytes?: number | null; memory_limit_bytes?: number | null; disk_free_bytes?: number | null;
};
type Decision = {
 stage: string; component: string; admission: string; would_admission?: string;
 reason_code: string; would_reason_code?: string; proposed_limit?: number | null; would_limit?: number | null;
 effective?: number | null; observed_revision?: number | null; requested_revision?: number;
 next_evaluation_at?: number | null; evidence_at?: number | null; observation?: Observation;
};
type Snapshot = { config: Config; decisions: Decision[]; runtime?: {
 observation?: Observation; analysis_waits?: { deferred?: number | null; blocked?: number | null };
} };
const modes: Record<Mode, string> = { balanced: '均衡', throughput: '吞吐优先', resource_saver: '节省资源', maintenance: '维护' };
const stages: Record<string, string> = { collection: '图片采集', analysis: 'AI 分析', release: '签名发布' };
const components: Record<string, string> = { cloud: '云端', behance: 'Behance', huaban: '花瓣', zcool: '站酷', analysis: '分析执行器', release: '发布执行器' };
const admissions: Record<string, string> = { allow: '可进入后续检查', defer: '暂缓新任务', blocked: '停止新任务', unknown: '资源待核验' };
const reasons: Record<string, string> = {
 resource_available: '资源检查通过，仍需核对额度、权限和来源限制', resource_policy_disabled: '资源策略未启用，沿用现有控制',
 inflight_reconciliation_exempt: '已在途任务继续收尾与对账', manual_pause: '人工暂停仍然有效', maintenance: '维护中，不接新任务',
 resource_observation_unavailable: '尚无可用的容器资源观测', resource_observation_stale: '资源观测已过期',
 database_unavailable: '数据库写入状态待核验', memory_unknown: '容器内存预算待核验', memory_headroom: '内存工作集与恢复余量不足',
 disk_unknown: '数据盘空间待核验', disk_recovery_reserve: '磁盘恢复余量不足', cpu_window_unknown: '等待完整 CPU 采样窗口',
 image_data_volume_unavailable: '图片数据盘不可用，已暂停新图写入',
 cpu_pressure: 'CPU 持续繁忙，延后新任务', cpu_reduced_concurrency: 'CPU 持续繁忙，降低分析领取上限',
 resource_wait_deadline: '资源等待已到期限，需要人工处理',
};
function reasonLabel(value?: string) { return value ? reasons[value] || '执行器返回了其他限制，请查看任务记录' : '尚无判定原因'; }
function bytes(value?: number | null) { return value == null ? '未知' : value >= 1024 ** 3 ? `${(value / 1024 ** 3).toFixed(2)} GiB` : `${Math.round(value / 1024 ** 2)} MiB`; }

export default function ResourceDecisions({ isAdmin }: { isAdmin: boolean }) {
 const path = '/operations/resource-manager';
 const client = useQueryClient();
 const [draft, setDraft] = useState<{ snapshot: Snapshot; enabled: boolean; mode: Mode; reason: string } | null>(null);
 const [actionError, setError] = useState(''), [notice, setNotice] = useState(''), [busy, setBusy] = useState(false);
 const [now, setNow] = useState(Date.now() / 1000);
 const writing = useRef(false);
 const query = useStatusQuery<Snapshot>(path, { interval: 10000, enabled: !draft && !busy });
 const data = draft?.snapshot ?? query.data, error = actionError || query.error?.message;
 const enabled = draft?.enabled ?? data?.config.enabled ?? false;
 const mode = draft?.mode ?? data?.config.mode ?? 'balanced';
 const reason = draft?.reason ?? '';
 function edit(changes: Partial<{ enabled: boolean; mode: Mode; reason: string }>) {
  if (data) setDraft(previous => ({ ...(previous ?? { snapshot: data, enabled, mode, reason }), ...changes }));
 }
 useEffect(() => {
  // Age and expiry keep advancing while a user is editing a frozen snapshot.
  const timer = window.setInterval(() => setNow(Date.now() / 1000), 10000);
  return () => clearInterval(timer);
 }, []);
 async function reset() {
  if (writing.current) return;
  writing.current = true; setBusy(true);
  try {
   await query.refetch({ throwOnError: true });
   setDraft(null); setError(''); setNotice('已重新读取当前配置。');
  } catch (e) { setError((e as Error).message); }
  finally { writing.current = false; setBusy(false); }
 }
 async function save() {
  if (!data || !isAdmin || writing.current || !reason.trim()) return;
  writing.current = true; setBusy(true); setNotice('');
  const leaving = data.config.mode === 'maintenance' && mode !== 'maintenance';
  try {
   await client.cancelQueries({ queryKey: statusKey(path), exact: true });
   const value = await request<Snapshot>(path, 'PUT', {
    changes: { enabled, mode }, expected_revision: data.config.revision, reason: reason.trim(),
    ...(leaving ? { maintenance_id: data.config.maintenance?.maintenance_id } : {}),
   });
   client.setQueryData(statusKey(path), value);
   setDraft(null); setError('');
   setNotice(value.config.maintenance_exit?.manual_configuration_changed && leaving
    ? '已退出维护，保留维护期间的人工暂停修改。实际状态等待执行器确认。'
    : '资源配置已保存。实际运行状态仍以执行器确认和任务记录为准。');
  } catch (e) { setError(`${(e as Error).message} 当前填写内容已保留；请重新读取后再提交。`); }
  finally { writing.current = false; setBusy(false); }
 }
 const observation = data?.decisions.find(item => item.observation)?.observation || data?.runtime?.observation;
 const age = observation?.observed_at == null ? null : Math.max(0, Math.floor(now - observation.observed_at));
 const stale = observation?.valid_until != null && now > observation.valid_until;
 const quality = stale ? '已过期' : observation?.quality === 'measured' ? '已测量' : observation?.quality === 'stale' ? '已过期' : '不可用';
 const priorMode = data?.config.maintenance?.previous_mode || 'balanced';
 const maintenanceActive = data?.config.mode === 'maintenance';
 const policyActive = Boolean(data?.config.enabled || maintenanceActive);
 return <section className="resource-decisions" aria-labelledby="resource-decisions-title">
  <header className="resource-heading"><div><h2 id="resource-decisions-title">资源调度</h2><p>资源只约束新任务；已有响应、上传回执与结果对账继续收尾。</p></div>
   <button className="button secondary" disabled={busy} onClick={() => void reset()}>重新读取配置</button></header>
  {error && <p role="alert" className="error-box">{error} 下方快照可能已经过期。</p>}
  {notice && <p role="status" className="notice">{notice}</p>}
  {!data ? <p aria-busy={!error}>{error ? '资源配置暂不可用。' : '正在读取资源配置…'}</p> : <>
   <p className={`resource-policy ${policyActive ? 'resource-policy-enabled' : ''}`}>
    <strong>{maintenanceActive ? '维护生效 · 停止新业务' : data.config.enabled ? '资源策略已启用' : '仅预览 · 资源策略未启用'}</strong>
    <span>当前配置：{modes[data.config.mode]} · 版本 {data.config.revision}。{maintenanceActive ? '维护独立生效，关闭资源准入开关不会退出维护；已有任务继续收尾。' : policyActive ? '实际领取还需执行器复查。' : '预览结果不会改变当前任务领取。'}</span>
   </p>
   <div className="resource-metrics" aria-label="容器资源观测">
    <div><span>容器内存 / 上限</span><strong>{bytes(observation?.memory_current_bytes)} / {bytes(observation?.memory_limit_bytes)}</strong></div>
    <div><span>CPU 配额使用率</span><strong>{observation?.cpu_utilization_of_quota == null ? '未知' : `${(observation.cpu_utilization_of_quota * 100).toFixed(1)}%`}</strong><small>有效配额：{observation?.cpu_quota_cores == null ? '未知' : `${observation.cpu_quota_cores} 核`}</small></div>
    <div><span>数据盘可用空间</span><strong>{bytes(observation?.disk_free_bytes)}</strong></div>
    <div><span>观测有效性</span><strong>{quality}</strong><small>{age == null ? '尚无采样时间' : `${age} 秒前采样`}</small></div>
   </div>
   <p className="resource-note">CPU 百分比按容器有效配额计算。未知值不会按零处理；过期数字仅供查看历史快照。</p>
   {data.runtime?.analysis_waits && <p className="resource-note">分析资源等待记录：延期 {data.runtime.analysis_waits.deferred ?? '未知'} 项，已阻塞 {data.runtime.analysis_waits.blocked ?? '未知'} 项。来自持久任务记录；已阻塞任务不会自动重新执行。</p>}
   <div className="resource-table-wrap"><table className="resource-table"><caption>新任务准入与执行上限（任务数）</caption><thead><tr><th scope="col">环节</th><th scope="col">用户期望</th><th scope="col">策略上限</th><th scope="col">执行器确认</th><th scope="col">准入与原因</th></tr></thead><tbody>
    {data.decisions.map(item => {
     const status = policyActive ? item.admission : item.would_admission || item.admission;
     const decisionReason = policyActive ? item.reason_code : item.would_reason_code || item.reason_code;
     const limit = policyActive ? item.proposed_limit : item.would_limit ?? item.proposed_limit;
     return <tr key={`${item.stage}-${item.component}`}><th scope="row">{stages[item.stage] || '其他环节'}<small>{components[item.component] || '执行分量'}</small></th>
      <td>{item.stage === 'analysis' ? `${data.config.desired.analysis_max_inflight} 个在途` : '沿用现有限制'}</td>
      <td>{limit == null ? '未知' : `${limit} 个`}{!policyActive && <small>预览值</small>}</td>
      <td>{typeof item.effective === 'number' && item.observed_revision === data.config.revision && !stale ? `${item.effective} 个` : '等待执行器确认'}</td>
      <td><strong>{!policyActive && '预览：'}{admissions[status] || '待核验'}</strong><small>{reasonLabel(decisionReason)}</small>
       {policyActive && item.next_evaluation_at != null && <small>下次资源检查：{dateLabel(item.next_evaluation_at)}（非完成时间）</small>}
       {status === 'blocked' && <small>{policyActive ? '此配置下' : '启用此策略时'}不会自动启动新任务。</small>}</td></tr>;
    })}
    {!data.decisions.length && <tr><td colSpan={5}>尚无准入判定。</td></tr>}
   </tbody></table></div>
   {isAdmin ? <form className="resource-form" onSubmit={event => { event.preventDefault(); void save(); }}>
    <fieldset disabled={busy}><legend>调整资源策略</legend>
     <label className="resource-toggle"><input type="checkbox" checked={enabled} onChange={event => { edit({ enabled: event.target.checked }); }} />启用资源准入策略</label>
     <label htmlFor="resource-mode">运行模式<select id="resource-mode" value={mode} onChange={event => { edit({ mode: event.target.value as Mode }); }}>
      {(data.config.mode === 'maintenance' ? ['maintenance', priorMode] : Object.keys(modes)).map(value => <option key={value} value={value}>{data.config.mode === 'maintenance' && value !== 'maintenance' ? `退出维护，恢复${modes[value as Mode]}` : modes[value as Mode]}</option>)}
     </select></label>
     <p className="resource-note">均衡保留更多内存余量；吞吐优先仍遵守硬上限；节省资源减少并发；维护独立停止新业务，不受资源开关影响。退出维护恢复原模式，并保留期间人工修改。关闭此策略后仍遵守人工暂停。</p>
     <label htmlFor="resource-change-reason">操作原因<input id="resource-change-reason" required maxLength={500} value={reason} onChange={event => { edit({ reason: event.target.value }); }} placeholder="说明这次模式调整的原因" /></label>
     <button className="button" type="submit" disabled={!reason.trim()}>{busy ? '正在保存…' : '保存资源策略'}</button>
     <small>编辑期间保留当前版本；若配置已被他人修改，保存会提示冲突。</small>
    </fieldset>
   </form> : <p className="resource-note">当前为只读查看，修改策略需要管理员权限。</p>}
  </>}
 </section>;
}
