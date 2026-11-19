import {dateLabel,type Source} from './api';
import {shanghaiTime} from './localCollectorState';

export default function SourceOverview({sources}:{sources:Source[]}) {
 return <section className="source-overview" aria-label="来源运行状态">
  <div className="source-overview-heading"><div><h2>来源运行状态</h2><p className="muted">计划、会话和实际入池分别显示。单图人工验证不代表持续采集可用。</p></div><span className="tag">每 10 秒刷新</span></div>
  <div className="source-operation-grid">{sources.filter(source=>!['test','research'].includes(source.category)).map(source=>{
   const status=source.operations,quota=status?.quota,local=status?.execution_kind==='local_agent';
   const time=local?shanghaiTime:dateLabel;
   return <article className="source-operation" key={source.id} data-source-id={source.id}>
    <div className="source-operation-title"><h3>{source.label}</h3><span className={`tag ${status?.state==='running'?'brand':''}`}>{status?.label||'运行状态未知'}</span></div>
    <p className="muted source-operation-description">{local?'由已接入的电脑执行，图片写入本工作台；状态以实际运行记录为准。':source.description?.replaceAll('已验证','已提供适配')||'等待来源说明'}</p>
    <dl className="source-operation-facts">
     <div><dt>{local?'本机自动任务':'采集计划'}</dt><dd>{local?(status?.local_agent_enabled?'已开启':'已暂停'):status?`${status.plan_count} 个 / ${status.enabled_plan_count} 个启用`:'未知'}</dd></div>
     <div><dt>今日新增入池</dt><dd>{status?.today.imported??'未知'}{status?.today.imported!==null&&status?.today.imported!==undefined?' 张':''}</dd></div>
     <div><dt>最近采集</dt><dd>{status?.last_collection_at?time(status.last_collection_at):'尚无运行记录'}</dd></div>
     <div><dt>访问会话</dt><dd>{status?.session.label||'状态未知'}</dd></div>
     <div><dt>来源日目标</dt><dd>{quota?.quota_configured?`${quota.source_target??'未知'} 张`:'未单独配置'}</dd></div>
     <div><dt>当前可采余额</dt><dd>{quota?.allowed_remaining===null||quota?.allowed_remaining===undefined?'未知':`${quota.allowed_remaining} 张`}</dd></div>
    </dl>
    <p className="source-operation-note">北京时间 · 只计采集器去重入池，不含人工样本，不代表 DeepFlare 已接收。</p>
    {status?.session.checked_at&&<p className="source-operation-note">{local?'执行器最近连接':'会话最近检查'}：{time(status.session.checked_at)}</p>}
    {status?.collection_evidence.successful_runs?<p className="source-operation-note">已有 {status.collection_evidence.successful_runs} 次运行带回图片，覆盖 {status.collection_evidence.successful_days} 天；持续运行仍需观察。</p>:<p className="source-operation-note">尚无{local?'自动任务':'正式计划'}带回图片的记录。</p>}
    {status?.quota_error&&<p className="source-operation-warning" role="status">{status.quota_error}</p>}
    {status?.last_failure&&<div className="source-operation-warning"><strong>最近未完成原因</strong><p>{status.last_failure.label}</p><small>{time(status.last_failure.at||undefined)}</small></div>}
   </article>;
  })}</div>
 </section>;
}
