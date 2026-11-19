import { useEffect, useState } from 'react';
import { ApiError, request, safeUrl } from './api';
import './Projects.css';

type Count = number | null;
type Role = 'hero' | 'overview' | 'detail' | 'application' | 'process' | 'comparison' | 'unknown';
type Gate = { status: string; reasons: string[] };
type Member = { asset_id: string; image_sha: string; role: Role; title: string; thumbnail_url?: string };
type Project = {
 id: string; revision: number; hero_asset_id: string | null; members: Member[];
 source_project: { source_id: string; source_url?: string; item_kind: string; identity_status: string; manifest: { coverage_state: string } };
 source_snapshot?: { stale: boolean; acquired_count: number; excluded_member_count: number; manifest: { coverage_state: string; expected_count: Count; discovered_count: Count }; proof: { stop_reason: string } } | null;
 qualification: { status: string; qualified: boolean | null; checked_at?: string; reason?: string; gates?: Record<string, Gate>; verification?: string };
};
type SourceReport = {
 source_id: string; new_unique_images: Count; retained_entry_groups_touched: Count;
 duplicate_import_receipts: Count; first_qualified_events: Count; relationship_save_rate: number | null;
 source_project_records: Count; confirmed_source_projects: Count; qualification_states: Record<string, number>;
 discovered_projects: Count; discovered_images: Count; manifest_states: Record<string, number>; backlog_age_seconds: Count;
};
type Report = {
 day: string; timezone: string; new_unique_images: Count; source_entry_groups_touched: Count;
 independent_design_projects: Count; effective_cases: Count; first_qualified_events: Count;
 source_project_records: Count; unlinked_asset_records: Count; sources: SourceReport[];
};
type Page = { items: Project[]; total: number; page: number; page_size: number };
const sources: Record<string, string> = { adsofbrands: 'Ads of Brands', potw: 'Packaging of the World', bpando: 'BP&O', itsnicethat: "It's Nice That", huaban: '花瓣', zcool: '站酷', behance: 'Behance' };
const roles: Record<Role, string> = { hero: '主图', overview: '辅助总览', detail: '细节', application: '应用展示', process: '制作过程', comparison: '对比', unknown: '未指定' };
const coverage: Record<string, string> = { unknown: '完整性未知', partial: '部分图片', snapshot_complete: '来源快照完整', truncated: '采集有截断', blocked: '采集受阻' };
const gateNames: Record<string, string> = { P0: '来源与完整性', P1: '分析依据', P2: '质量与角色', P3: '用途依据', P4: '签名版本' };
const reasons: Record<string, string> = {
 prerequisite_evidence_incomplete: '来源、分析或用途等前置依据不足，暂不核验发布包',
 source_snapshot_missing_or_stale: '缺少有效的来源结束证据，或图片关系变化后需重新核对快照',
 independent_project_identity_unverified: '独立项目身份尚未核实', manifest_not_complete: '图片集合尚未确认完整',
 project_images_missing: '缺少项目图片', project_asset_missing: '成员素材缺失', required_image_roles_missing: '尚未指定所需主图或辅助角色',
 project_image_missing_or_changed: '图片缺失或已发生变化', project_scoped_analysis_missing: '缺少该项目专属的分析依据',
 project_scoped_use_basis_missing: '缺少该项目专属的用途依据', analysis_missing_or_stale: '分析缺失或已过期',
 asset_quality_missing_or_stale: '收录状态或分类需要重新核对', use_basis_missing_or_stale: '用途依据缺失或已过期',
 signed_member_evidence_unavailable: '签名包或成员版本尚未核实', manifest_member_coverage_unproven: '项目成员与完整性记录不一致',
 project_asset_storage_inconsistent: '素材记录需要核对',
};
const count = (value: Count | undefined) => typeof value === 'number' && Number.isFinite(value) ? value.toLocaleString('zh-CN') : '未知';
const sourceLabel = (id: string) => sources[id] || '其他来源';
function checkedAt(value?: string) {
 if (!value) return '尚未核验';
 const date = new Date(value);
 return Number.isNaN(date.getTime()) ? '核验时间未知' : new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }).format(date);
}
function errorLabel(error: unknown) {
 if (error instanceof ApiError) {
  if (error.status === 409) return '记录已发生变化，请刷新后重新确认。';
  if (error.status === 403) return '当前账号没有操作权限，请联系管理员。';
  if (error.status === 401) return '登录已失效，请重新登录。';
 }
 return '暂时无法完成请求，请稍后重试。';
}
function Failure({ message, retry }: { message: string; retry?: () => void }) {
 return <div className="project-error" role="alert"><span>{message}</span>{retry && <button className="text-button" onClick={retry}>重试</button>}</div>;
}
function Thumbnail({ member }: { member: Member }) {
 const [failed, setFailed] = useState(false);
 const url = safeUrl(member.thumbnail_url);
 useEffect(() => setFailed(false), [url]);
 return <div className="project-thumb">{url && !failed ? <img src={url} alt={member.title || '项目图片'} loading="lazy" referrerPolicy="no-referrer" onError={() => setFailed(true)} /> : <span role="img" aria-label="图片暂不可用">图片暂不可用</span>}</div>;
}
function CaseCard({ item, canEdit, onSaved }: { item: Project; canEdit: boolean; onSaved: (item: Project) => void }) {
 const [draft, setDraft] = useState<Record<string, Role>>({}), [busy, setBusy] = useState(''), [error, setError] = useState(''), [notice, setNotice] = useState(''), [expanded, setExpanded] = useState(false);
 useEffect(() => { setDraft(Object.fromEntries(item.members.map(m => [m.asset_id, m.role]))); setError(''); }, [item.id, item.revision, item.members]);
 const changes = Object.fromEntries(item.members.filter(m => draft[m.asset_id] && draft[m.asset_id] !== m.role).map(m => [m.asset_id, draft[m.asset_id]]));
 const dirty = Object.keys(changes).length > 0;
 const title = item.members.find(m => m.asset_id === item.hero_asset_id)?.title || item.members[0]?.title || `${sourceLabel(item.source_project.source_id)} · 待整理项目`;
 const qualification = item.qualification;
 const stale = qualification.status === 'stale';
 const status = stale ? '证据已变化 · 待重新核验' : qualification.qualified === true ? '最近核验通过' : qualification.status === 'unknown' ? '尚未核验' : '尚未通过';
 const url = safeUrl(item.source_project.source_url);
 function selectRole(id: string, value: Role) {
  setNotice('');
  setDraft(previous => {
   const updated = { ...previous, [id]: value };
   if (value === 'hero') for (const other of Object.keys(updated)) if (other !== id && updated[other] === 'hero') updated[other] = 'overview';
   return updated;
  });
 }
 async function run(action: 'roles' | 'evaluate') {
  if (!canEdit || busy) return;
  setBusy(action); setError(''); setNotice('');
  try {
   await request(`/projects/${encodeURIComponent(item.id)}/${action}`, 'POST', { expected_revision: item.revision, ...(action === 'roles' ? { roles: changes } : {}) });
   // Mutation responses intentionally differ; use the public read projection.
   const fresh = await request<Project>(`/projects/${encodeURIComponent(item.id)}`);
   onSaved(fresh);
   setNotice(action === 'roles' ? '图片角色已保存，请重新核验项目资格。' : fresh.qualification.qualified ? '本次证据核验通过；下游接收与使用仍需单独验证。' : '核验已完成，请查看各项证据缺口。');
  } catch (e) { setError(errorLabel(e)); }
  finally { setBusy(''); }
 }
 return <article className="project-case" aria-label={title}>
  <div className="project-case-heading"><div><span className="project-source">{sourceLabel(item.source_project.source_id)} · {count(item.members.length)} 张图片</span><h3>{title}</h3></div><span className={`project-state ${stale ? 'stale' : qualification.qualified ? 'passed' : ''}`}>{status}</span></div>
  <div className="project-case-meta"><span>{coverage[(item.source_snapshot?.manifest || item.source_project.manifest).coverage_state] || '完整性未知'}</span><span>{item.source_project.identity_status === 'verified' ? '来源条目身份已核实' : '来源条目身份待核实'}</span>{url && <a href={url} target="_blank" rel="noopener noreferrer">查看原始来源 ↗</a>}</div>
  {item.source_snapshot && <p className="project-note">正文图片：预计 {count(item.source_snapshot.manifest.expected_count)} · 已发现 {count(item.source_snapshot.manifest.discovered_count)} · 已关联 {count(item.source_snapshot.acquired_count)}。{item.source_snapshot.excluded_member_count > 0 && `另有 ${item.source_snapshot.excluded_member_count} 张封面或历史图片未计入本次正文清单。`}{item.source_snapshot.stale ? '图片关系已变化，需要重新核对来源快照。' : item.source_snapshot.proof.stop_reason === 'explicit_full_page_modules_exhausted' ? '来源已声明整页加载结束，正文模块清单一致。' : '来源结束证据或图片获取仍不完整。'}</p>}
  <div className="project-members">{(expanded ? item.members : item.members.slice(0, 6)).map((member, index) => <div className="project-member" key={member.asset_id}>
   <Thumbnail member={member} /><div className="project-member-content"><span className="project-member-title">{member.title || `图片 ${index + 1}`}</span>{canEdit ? <label>图片角色<select aria-label={`${title} 图片 ${index + 1} 角色`} value={draft[member.asset_id] || member.role} disabled={!!busy} onChange={e => selectRole(member.asset_id, e.target.value as Role)}>{(Object.entries(roles) as [Role, string][]).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label> : <span className="project-role">{roles[member.role] || '未指定'}</span>}</div>
  </div>)}</div>
  {item.members.length > 6 && <button className="text-button" onClick={() => setExpanded(v => !v)}>{expanded ? '收起图片' : `展开全部 ${item.members.length} 张图片`}</button>}
  {!item.members.length && <p className="project-note">这个项目尚未关联图片，暂不能核验为有效案例。</p>}
  <div className="project-verification"><span>最近核验（北京时间）：{checkedAt(qualification.checked_at)}</span><span>接收与实际使用：未在本页验证</span></div>
  {qualification.gates && <details className="project-gates"><summary>{stale ? '查看上次核验记录（已过期）' : '查看资格依据与缺口'}</summary><ul>{Object.entries(gateNames).map(([key, label]) => {
   const gate = qualification.gates?.[key];
   return <li key={key}><strong>{key} · {label}</strong><span>{gate?.status === 'passed' ? '通过' : gate?.status === 'blocked' ? '未通过' : '未知'}</span>{gate?.reasons?.length ? <p>{Array.from(new Set(gate.reasons.map(reason => reasons[reason] || '证据尚不完整，需要进一步核对'))).join('；')}</p> : null}</li>;
  })}</ul></details>}
  {error && <Failure message={error} />}{notice && <p className="project-notice" role="status">{notice}</p>}
  {canEdit && <div className="project-case-actions"><div>{dirty && <span className="project-unsaved">角色尚未保存</span>}<small>核验只检查现有证据，不调用模型、不生成发布包。</small></div><button className="button secondary small" disabled={!!busy || !dirty} onClick={() => run('roles')}>{busy === 'roles' ? '正在保存…' : '保存角色'}</button><button className="button primary small" disabled={!!busy || dirty} title={dirty ? '请先保存角色再核验' : undefined} onClick={() => run('evaluate')}>{busy === 'evaluate' ? '正在核验…' : '核验资格'}</button></div>}
 </article>;
}

export default function Projects({ canEdit }: { canEdit: boolean }) {
 const [report, setReport] = useState<Report | null>(null), [data, setData] = useState<Page | null>(null);
 const [day, setDay] = useState(''), [page, setPage] = useState(1), [refresh, setRefresh] = useState(0), [summaryRefresh, setSummaryRefresh] = useState(0);
 const [reportLoading, setReportLoading] = useState(true), [listLoading, setListLoading] = useState(true), [reportError, setReportError] = useState(''), [listError, setListError] = useState('');
 useEffect(() => { let alive = true; setReportLoading(true); setReportError('');
  request<Report>(`/projects/summary${day ? `?day=${encodeURIComponent(day)}` : ''}`).then(value => { if (alive) setReport(value); }).catch(e => { if (alive) setReportError(errorLabel(e)); }).finally(() => { if (alive) setReportLoading(false); });
  return () => { alive = false; };
 }, [day, refresh, summaryRefresh]);
 useEffect(() => { let alive = true; setListLoading(true); setListError('');
  request<Page>(`/projects?page=${page}`).then(value => { if (alive) setData(value); }).catch(e => { if (alive) setListError(errorLabel(e)); }).finally(() => { if (alive) setListLoading(false); });
  return () => { alive = false; };
 }, [page, refresh]);
 function saved(item: Project) { setData(old => old ? { ...old, items: old.items.map(value => value.id === item.id ? item : value) } : old); setSummaryRefresh(value => value + 1); }
 const maxPage = Math.max(1, Math.ceil((data?.total || 0) / (data?.page_size || 20)));
 return <section className="project-page" aria-label="案例生产监控">
  <header className="page-heading"><div><p className="eyebrow">PROJECT PRODUCTION</p><h1>把图片，整理成有依据的案例。</h1><p className="subtitle">看清来源、项目关系和资格缺口，再判断哪些设计参考真正可用。</p></div><button className="button secondary" disabled={reportLoading || listLoading} onClick={() => setRefresh(value => value + 1)}>刷新数据</button></header>
  {!canEdit && <p className="project-viewer">只读账号 · 可查看统计、图片与核验记录；修改角色及核验需要编辑权限。</p>}
  <div className="project-section-title"><div><h2>来源日报</h2><p>北京时间自然日；图片与条目统计属于所选日期。</p></div><label>统计日期<input type="date" aria-label="统计日期" value={day || report?.day || ''} onChange={e => setDay(e.target.value)} /></label></div>
  {reportError ? <Failure message={reportError} retry={() => setSummaryRefresh(value => value + 1)} /> : reportLoading ? <p className="project-loading" role="status" aria-busy="true">正在读取来源日报…</p> : report && <>
   <div className="project-metrics" aria-label="四项生产指标">{[
    ['新增唯一图片', report.new_unique_images, '按图片内容去重'], ['涉及来源条目', report.source_entry_groups_touched, '条目不等于独立设计项目'],
    ['独立设计项目', report.independent_design_projects, '尚需跨来源身份核验'], ['有效案例', report.effective_cases, '未知不按零统计'],
   ].map(([label, value, note]) => <div className="project-metric" key={String(label)}><span>{label}</span><strong>{count(value as Count)}</strong><small>{note}</small></div>)}</div>
   <div className="project-first"><strong>该日首次资格事件：{count(report.first_qualified_events)}</strong><p>仅统计已有项目记录的首次资格事件；不代表全库真实新增有效案例数，也不代表 DeepFlare 已接收。</p></div>
   <div className="project-table-wrap" tabIndex={0} aria-label="按来源的所选日期统计"><table className="project-table"><thead><tr><th>来源</th><th>新增唯一图</th><th>涉及条目</th><th>重复导入回执</th><th>关系已保存</th><th>首次资格事件</th></tr></thead><tbody>{report.sources.map(source => <tr key={source.source_id}><th scope="row">{sourceLabel(source.source_id)}</th><td>{count(source.new_unique_images)}</td><td>{count(source.retained_entry_groups_touched)}</td><td>{count(source.duplicate_import_receipts)}</td><td>{source.relationship_save_rate == null ? '未知' : `${(source.relationship_save_rate * 100).toFixed(0)}%`}</td><td>{count(source.first_qualified_events)}</td></tr>)}</tbody></table></div>
   <p className="project-note">“重复导入回执”仅反映已有回执的外部来源，不是下载次数。无数据依据的统计保留“未知”。</p>
   <details className="project-inventory"><summary>当前库存 · 来源项目记录 {count(report.source_project_records)}，未关联素材 {count(report.unlinked_asset_records)}</summary><p className="project-note">以下是当前保留记录，与所选日期的新增量分开；不以两者相除计算通过率。发现量与积压年龄缺少完整台账时保留未知。</p><div className="project-inventory-grid">{report.sources.map(source => <div key={source.source_id}><strong>{sourceLabel(source.source_id)}</strong><span>来源项目记录 {count(source.source_project_records)}</span><span>来源内已核实项目 {count(source.confirmed_source_projects)}</span><span>发现项目 {count(source.discovered_projects)} · 发现图片 {count(source.discovered_images)}</span><span>积压年龄：{source.backlog_age_seconds == null ? '未知' : `${count(Math.ceil(source.backlog_age_seconds / 60))} 分钟`}</span><span>最近核验通过 {count(source.qualification_states?.qualified ?? 0)} · 证据过期 {count(source.qualification_states?.stale ?? 0)}</span><span>{Object.entries(coverage).map(([key, label]) => `${label} ${count(source.manifest_states ? source.manifest_states[key] ?? 0 : null)}`).join(' / ')}</span></div>)}</div></details>
  </>}
  <div className="project-section-title project-current-title"><div><h2>当前案例记录</h2><p>按当前库存分页展示，不按上方日报日期筛选；先指定主图，再检查资格依据。</p></div><span>{count(data?.total)} 条</span></div>
  {listError ? <Failure message={listError} retry={() => setRefresh(value => value + 1)} /> : listLoading ? <p className="project-loading" role="status" aria-busy="true">正在读取案例记录…</p> : data?.items.length ? <div className="project-list">{data.items.map(item => <CaseCard key={item.id} item={item} canEdit={canEdit} onSaved={saved} />)}</div> : <div className="project-empty"><h3>还没有项目案例记录</h3><p>图片需要先保存来源项目关系，才会出现在这里。现有图片不会因为此处为空而丢失。</p></div>}
  {data && data.total > 0 && <nav className="project-pagination" aria-label="案例分页"><button className="button secondary small" disabled={listLoading || page <= 1} onClick={() => setPage(value => value - 1)}>上一页</button><span>第 {page} / {maxPage} 页</span><button className="button secondary small" disabled={listLoading || page >= maxPage} onClick={() => setPage(value => value + 1)}>下一页</button></nav>}
 </section>;
}
