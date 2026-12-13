import { useRef, useState } from 'react';
import { request } from './api';
import { useStatusQuery } from './statusQueries';
import bookSpines from './samples/book-spines-hypothesis.json';

const states = { hypothesis: '待验证灵感', supported_in_context: '有应用支持', contested: '有争议' };
const emptyStates = { hypothesis: '还没有自动入库的待验证灵感', supported_in_context: '还没有获得应用支持的灵感', contested: '还没有标为有争议的灵感' };
type Method = { method_id: string; version: number; problem: string; principle: string;
 validation: keyof typeof states; design_move: {keep: string; vary: string[]}; match_reason: string;
 new_inference?: string; test?: string };
type Question = {id:string; text:string; missing:string; observation:string; title:string;
 last:null|{title:string; reason:string; observation:string};
 answer:null|{method_id:string; version:number; step:string; test:string}};
type Detail = Method & { known_before: string; new_inference: string; applies_when: string[]; fails_when: string[];
 transfer_example: string; test: string; reason: string; application_evidence_count: number;
 evidence: {asset_id: string; title: string; source_method?: string; source_path: string; revision: number; observation: string; ref: string; claim: string}[];
 applications: {role: string; version: number; task_context: string; basis: string; claim: string; assessed_by: string; channel: string}[] };

const choices = {helpful: '试过，有用', limited: '试过，有局限', failed: '试过，未解决问题',
 unknown: '试过，无法判断', not_applied: '选择后未执行', viewed: '只是浏览'};
function Feedback({method}: {method: Pick<Method,'method_id'|'version'>}) {
 const [choice, choose] = useState<keyof typeof choices>('helpful');
 const [context, setContext] = useState(''), [basis, setBasis] = useState('');
 const [state, setState] = useState(''), [busy, setBusy] = useState(false);
 const ids = useRef<{application: string; event: string; signature: string} | null>(null);
 async function submit() {
  if (busy) return;
  const signature = JSON.stringify([choice, context, basis]);
  if (!ids.current || ids.current.signature !== signature) ids.current =
   {application: ids.current?.application ?? crypto.randomUUID(), event: crypto.randomUUID(), signature};
  setBusy(true); setState('');
  try {
   await request('/emergence/feedback','POST',{application_id:ids.current.application, event_id:ids.current.event,
    method_id:method.method_id, method_version:method.version, adopted:choice !== 'viewed',
    execution:choice === 'viewed' ? 'unknown' : choice === 'not_applied' ? 'not_applied' : 'applied',
    outcome:choice === 'viewed' || choice === 'not_applied' ? 'unknown' : choice,
    assessed_by:'designer', task_context:context.trim(), basis:basis.trim()});
   setState('saved');
  } catch(e) { setState(e instanceof Error ? e.message : '反馈未提交，请重试。'); }
  finally { setBusy(false); }
 }
 if (state === 'saved') return <p role="status">已记录对第 {method.version} 版的反馈。后台复核时会核对这次应用的任务和结果。 <button className="text-button" onClick={() => {
  ids.current=null; setState(''); setContext(''); setBasis(''); choose('helpful');
 }}>记录另一次应用</button></p>;
 return <details className="sample-evidence"><summary>记录应用反馈</summary>
  <form className="em-feedback" onSubmit={e => {e.preventDefault(); void submit();}}>
   <label>这次应用的结果<select disabled={busy} value={choice} onChange={e=>choose(e.target.value as keyof typeof choices)}>
    {Object.entries(choices).map(([v,label])=><option key={v} value={v}>{label}</option>)}</select></label>
   <label>任务与约束（选填）<input disabled={busy} value={context} maxLength={800} onChange={e=>setContext(e.target.value)} /></label>
   <label>你观察到了什么？（选填）<textarea disabled={busy} rows={2} value={basis} maxLength={800} onChange={e=>setBasis(e.target.value)} /></label>
   <p className="sample-note">反馈摘要可用于模型复核。请勿填写客户身份、原始提示词或未获准分享的内容。</p>
   {state && <p role="alert">{state}</p>}<button className="button secondary" disabled={busy}>{busy?'正在提交…':'提交反馈'}</button>
  </form></details>;
}

function Details({method,canEdit}: {method: Pick<Method,'method_id'|'version'|'new_inference'|'test'>; canEdit: boolean}) {
 const r = useStatusQuery<Detail>('/emergence/methods/'+encodeURIComponent(method.method_id)+'?version='+method.version,
  {refreshWhenVisible:true,interval:15000});
 if (r.isError) return <p role="alert">此版本暂不可读。 <button className="text-button" onClick={()=>void r.refetch()}>重新读取</button></p>;
 if (!r.data || r.isPlaceholderData) return <p role="status">正在核对版本与来源…</p>;
 const d=r.data;
 const sources = Array.from(new Map(d.evidence.map(e => [e.asset_id, e])).values());
 const rows = [['原做法概括',d.known_before]];
 if (d.applies_when.join('；')!==d.problem) rows.push(['适用条件',d.applies_when.join('；')]);
 rows.push(['失效信号',d.fails_when.join('；')]);
 if (d.transfer_example!==d.new_inference) rows.push(['换一个任务',d.transfer_example]);
 if (!method.new_inference) rows.push(['新增的设计选择',d.new_inference]);
 if (!method.test) rows.push(['怎样验证',d.test]);
 return <div className="em-detail"><dl className="sample-guidance">{rows.map(([label,value])=>
  <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
  {sources.some(e=>e.source_method) && <details className="sample-evidence"><summary>对照原整理卡</summary>
   <ul>{sources.filter(e=>e.source_method).map(e=><li key={e.asset_id}><strong>{e.title}</strong><p>{e.source_method}</p></li>)}</ul></details>}
  <h5>观察依据</h5><ul>{d.evidence.map((e,i)=><li key={i}>{e.observation} <a href={'/workbench/api'+e.source_path}
   target="_blank" rel="noopener noreferrer">{e.title} · 审核版 {e.revision}</a>{e.claim!==e.observation && <small>支持的判断 · {e.claim}</small>}</li>)}</ul>
  <h5>应用与反例</h5>{!d.applications.length ? <p>还没有可引用的应用反馈。</p> :
   <ul>{d.applications.map((a,i)=><li key={i}><strong>{a.role==='counterexample'?'反例':a.role==='application_support'?'应用支持':a.role==='prior_application'?'先前设计做法的记录':'执行记录'}</strong>
    {' · 第 '+a.version+' 版 · '+(a.assessed_by==='agent'?'Agent 自评':a.channel==='drawing_agent'?'Agent 代传的设计师意见':'设计师评价')}
    <p>{a.task_context} {a.basis}</p><small>{a.claim}</small></li>)}</ul>}
  {canEdit && <Feedback method={method}/>}</div>;
}

function Card({m, canEdit}: {m: Method; canEdit: boolean}) {
 const [open,setOpen]=useState(false);
 return <article className="em-method"><header><h4>{m.principle}</h4><span className="sample-verdict" data-state={m.validation}>{states[m.validation]}</span></header>
  <p>{m.problem}</p>{m.match_reason.startsWith('关联词') && <small>{m.match_reason}</small>}<dl className="em-move"><div><dt>固定</dt><dd>{m.design_move.keep}</dd></div>
   <div><dt>允许变化</dt><dd>{m.design_move.vary.join('、')}</dd></div></dl>
  <dl className="sample-guidance">
   {m.new_inference && <div><dt>新增的设计选择</dt><dd>{m.new_inference}</dd></div>}
   {m.test && <div><dt>怎样验证</dt><dd>{m.test}</dd></div>}
  </dl>
  <button className="text-button" aria-expanded={open} onClick={()=>setOpen(!open)}>{open?'收起详情':'查看边界与依据'} · 第 {m.version} 版</button>
  {open && <Details method={m} canEdit={canEdit}/>}</article>;
}

function QuestionCard({item,canEdit}: {item:Question;canEdit:boolean}) {
 const [open,toggle]=useState(false);
 const {answer,last}=item;
 return <article className="em-method">
  <header><h4>{item.text}</h4><span className="sample-verdict" data-state={answer?'hypothesis':'waiting'}>
   {answer?'有待验证的回答':last?'比较后仍待补充':'等待新素材'}</span></header>
  <p>{item.title} · {item.observation}</p>
  <dl className="sample-guidance em-question-data">
   <div><dt>{answer?'原先缺少':'还想看到'}</dt><dd>{item.missing}</dd></div>
   {last && <div><dt>新线索</dt><dd>{last.title} · {last.observation}</dd></div>}
   {last && <div><dt>比较结果</dt><dd>{last.reason}</dd></div>}
   {answer && <><div><dt>可以试试</dt><dd>{answer.step}</dd></div>
    <div><dt>怎样验证</dt><dd>{answer.test}</dd></div></>}
  </dl>
  {answer && <><button className="text-button" aria-expanded={open} onClick={()=>toggle(!open)}>
   {open?'收起回答':'查看回答与两件原作'} · 第 {answer.version} 版</button>
   {open && <Details method={{...answer,new_inference:answer.step}} canEdit={canEdit}/>}</>}
 </article>;
}

export default function EmergenceLibrary({canEdit}: {canEdit:boolean}) {
 const [input,setInput]=useState(''), [query,setQuery]=useState(''), [filter,setFilter]=useState(''), [offset,page]=useState(0);
 const url='/emergence/methods?q='+encodeURIComponent(query)+'&limit=10&offset='+offset+(filter?'&validation='+filter:'');
 const asking=filter==='questions';
 const r=useStatusQuery<{items: Method[];has_more:boolean}>(url,{enabled:!asking,refreshWhenVisible:true,interval:15000});
 const questions=useStatusQuery<{items:Question[];has_more:boolean}>(
  '/emergence/questions?q='+encodeURIComponent(query)+'&limit=10&offset='+offset,
  {enabled:asking,refreshWhenVisible:true,interval:15000});
 const active=asking?questions:r;
 return <section className="modal-body sample-preview em-library"><form className="method-search" role="search"
  onSubmit={e=>{e.preventDefault();setQuery(input.trim());page(0);}}>
  <label htmlFor="em-question">{asking?'Omni 正在追问什么？':'你想解决什么设计问题？'}</label>
  <div><input id="em-question" value={input} maxLength={200} placeholder="例如，更换主体和配色时，怎样保留系列感？"
   onChange={e=>setInput(e.target.value)}/><button className="button primary">{asking?'查找问题':'查找假设'}</button></div></form>
  <div className="em-states" role="group" aria-label="按验证状态筛选">
   {Object.entries({'':'全部灵感',questions:'持续追问',...states}).map(([value,label])=>
    <button type="button" key={value} aria-pressed={filter===value} onClick={()=>{setFilter(value);page(0);}}>{label}</button>)}
  </div>
  {asking ? <section aria-live="polite">{questions.isError ? <p role="alert">问题读取失败。 <button className="text-button" onClick={()=>void questions.refetch()}>重新读取</button></p>
   : !questions.data || questions.isPlaceholderData ? <p role="status">正在查找问题…</p>
   : questions.data.items.length ? questions.data.items.map(item=><QuestionCard key={item.id} item={item} canEdit={canEdit}/>)
   : <div className="sample-empty"><strong>{query || offset?'没有匹配的问题':'还没有可展示的问题'}</strong>
     <p>Omni 会从作品的可见细节提出问题。新素材带来相关线索时，它会把两件作品放在一起重新比较。</p></div>}</section>
   : <section aria-live="polite">{r.isError ? <p role="alert">设计假设读取失败。 <button className="text-button" onClick={()=>void r.refetch()}>重新读取</button></p>
   : !r.data || r.isPlaceholderData ? <p role="status">正在查找设计假设…</p>
   : r.data.items.length ? <>{r.data.items.map(m=><Card key={m.method_id+'-'+m.version} m={m} canEdit={canEdit}/>)}</>
   : <div className="sample-empty"><strong>{query || offset ? '没有匹配的设计假设' : emptyStates[filter as keyof typeof states] ?? '还没有可展示的设计假设'}</strong>
    <p>{query || filter || offset ? '可以换一个设计问题，或清除筛选再试。' : '有观察依据的新判断会出现在这里。你也可以先查看整理做法或五图小样。'}</p></div>}</section>}
  {filter===bookSpines.validation && !query && !offset && <details className="sample-evidence em-example">
   <summary>讨论示例 · {bookSpines.title}</summary>
   <dl className="sample-guidance">
    <div><dt>画面线索</dt><dd>{bookSpines.observation}</dd></div>
    <div><dt>待验证的选择</dt><dd>{bookSpines.new_inference}</dd></div>
    <div><dt>怎样验证</dt><dd>{bookSpines.test}</dd></div>
    <div><dt>何时要改</dt><dd>{bookSpines.fails_when}</dd></div>
   </dl><small>来自{bookSpines.origin}，尚未试作。</small>
  </details>}
  {(offset>0 || active.data?.has_more) && <div className="em-paging"><button className="text-button" disabled={!offset} onClick={()=>page(offset-10)}>上一页</button>
   <span>第 {offset/10+1} 页</span><button className="text-button" disabled={!active.data?.has_more || active.isPlaceholderData} onClick={()=>page(offset+10)}>下一页</button></div>}
 </section>;
}
