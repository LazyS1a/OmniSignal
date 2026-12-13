import { useStatusQuery } from './statusQueries';

type Ledger = {mode: string; recent: {id: string; lane: string; status: string; reason: string;
 outputs: number | null; receipt: {model: string; usage: {total_tokens?: number}|null}|null}[];
 readiness?: {worker_enabled: boolean; specialist_enabled: boolean; has_material: boolean;
 text_configured: boolean; daily_limit: number | null; reserved_today: number; desktop_read: boolean; max_tokens: number | null};
 output_stats?: {lane: string; prompt: string; model: string; samples: number; truncated: number;
 mean: number | null; p95: number | null}[];
 questions?: {id:string; origin:string; lane:string; state:string; text:string; title:string; observation:string;
 missing:string; last:null|{title:string; observation:string; reason:string; job:string};
 answer:null|{step:string; test:string}}[];
 pending_events: number; requests: number; zero_output: number; held_feedback: number };
const labels: Record<string,string>={queued:'待处理', running:'运行中', completed:'已完成', stale:'输入已变化',
 waiting:'等待新素材',proposed:'有待验证的回答',
 failed:'失败', blocked:'已阻塞',capability_unavailable:'未配置获准的多材料文字模型', daily_budget:'当日额度已用尽或未配置',
 awaiting_provider_confirmation:'等待供应商核对，未重发', invalid_model_output:'模型输出或引用未通过校验',
 output_token_limit:'达到输出长度上限，候选未完整返回',
 input_size_limit:'本批输入超过字节上限，请减少材料数量',
 analysis_paused:'分析暂停或当前资源不足', input_or_catalog_changed:'输入或方法版本已变化', source_unavailable:'来源已失效',
 shadow:'影子运行',live:'正式运行',off:'已关闭', pending:'等待执行',submitted:'已登记请求'};
export default function EmergenceRuns(){
 const q=useStatusQuery<Ledger>('/emergence/runs',{interval:15000,refreshWhenVisible:true});
 const checks=q.data?.readiness;
 return <section className="operations"><h1>涌现任务</h1>
  {q.isError ? <p role="alert">任务记录暂不可读。 <button className="text-button" onClick={()=>void q.refetch()}>重新读取</button></p>:
  !q.data ? <p role="status">正在读取任务记录…</p> : <>
   <p>生成{labels[q.data.mode]}。待处理事件 {q.data.pending_events}，已登记请求 {q.data.requests} 次，完成且零产出 {q.data.zero_output} 次。</p>
   {checks && <section className="ops-events"><h2>接入检查</h2><ul>
    <li><strong>{checks.has_material?'已有可用的整理卡':'暂无可用的整理卡'}</strong>
     <p>专项读图{checks.specialist_enabled?'已开启':'未开启'}。{!checks.has_material && '请选择允许分析和展示的作品，完成专项读图，并在审核时绑定观察编号。'}</p></li>
    <li><strong>后台执行{checks.worker_enabled?'已开启':'未开启'}</strong>
     <p>文字模型{checks.text_configured?'已配置并获准使用':'缺少配置或授权'}。{checks.daily_limit===null?'请核对涌现配置。':`今日已登记 ${checks.reserved_today} 次，日额度 ${checks.daily_limit} 次（UTC）。单次输出上限 ${checks.max_tokens} tokens。`}</p></li>
    <li><strong>桌面读取{checks.desktop_read?'已开启':'未开启'}</strong><p>桌面只显示正式库中的可读版本。影子任务的结果仅供核对。</p></li>
   </ul></section>}
   <section className="ops-events"><h2>持续追问</h2>
    {!q.data.questions?.length ? <p>暂无可读问题。审核通过的作品有了观察依据后，模型可以留下问题和缺少的线索。</p>
     : <ul>{q.data.questions.map(item=><li key={item.id}>
      <small>{labels[item.lane]} · {labels[item.state]} · {item.origin}</small>
      <p><strong>{item.text}</strong></p><p>{item.title} · {item.observation}</p>
      <p>所需线索 · {item.missing}</p>
      {item.last && <><p>再次比较 · {item.last.title} · {item.last.observation}</p>
       <p>{labels[item.last.reason]||item.last.reason}</p><small>{item.last.job}</small></>}
      {item.answer && <p>待验证 · {item.answer.step} {item.answer.test}</p>}
     </li>)}</ul>}
   </section>
   {!!q.data.output_stats?.length && <section className="ops-events"><h2>最近 30 条任务的输出用量</h2>
    <ul>{q.data.output_stats.map(s=><li key={JSON.stringify([s.lane,s.model,s.prompt])}>
     <strong>{labels[s.lane]} · {s.model} · {s.prompt}</strong>
     <p>{s.samples ? `${s.samples} 条已完成任务报告了输出用量，平均 ${s.mean} tokens，P95 为 ${s.p95} tokens。` : '暂无已完成任务的输出用量。'}
      另有 {s.truncated} 次达到上限后截断。</p>
    </li>)}</ul></section>}
   {q.data.held_feedback>0 && <p>有 {q.data.held_feedback} 条集中反馈已隔离，未计入应用依据。</p>}
   {!q.data.recent.length ? <p>尚无推理任务记录。</p> : <section className="ops-events"><h2>最近任务</h2><ul>
    {q.data.recent.map(j=><li key={j.id}><strong>{labels[j.status]} · {labels[j.lane]}</strong>
     <p>{labels[j.reason]||j.reason}{j.outputs!==null && ' · 写入 '+j.outputs+' 个方法版本'}</p>
     <small>{j.id}{j.receipt && ' · '+j.receipt.model+' · '+(j.receipt.usage?.total_tokens===undefined?'未返回用量':j.receipt.usage.total_tokens+' tokens')}</small></li>)}
   </ul></section>}
  </>}</section>;
}
