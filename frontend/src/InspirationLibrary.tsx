import { useState } from 'react';
import { safeUrl } from './api';
import { useStatusQuery } from './statusQueries';

type Evidence = { asset_id: string; title: string; url: string; revision: number; sha256: string;
 source_revision: number; model: string; provenance: string;
 observations: { id: string; text: string }[] };
type Method = { id: string; task: string; method: string; applicability: string; limitations: string;
 evidence_count: number; evidence: Evidence[] };

export default function InspirationLibrary() {
 const [input, setInput] = useState('');
 const [query, setQuery] = useState('');
 const result = useStatusQuery<{items: Method[]}>('/inspiration-methods?q=' + encodeURIComponent(query), {refreshWhenVisible: true});
 const loading = result.isPending || result.isPlaceholderData;
 const items = result.data?.items ?? [];
 return <section className="modal-body sample-preview inspiration-library">
  <form className="method-search" role="search" onSubmit={e => { e.preventDefault(); setQuery(input.trim()); }}>
   <label htmlFor="method-question">你想解决什么设计问题？</label>
   <div><input id="method-question" maxLength={200} value={input} onChange={e => setInput(e.target.value)}
    placeholder="例如，怎样让包装的不同口味一眼可分？" /><button className="button primary" type="submit">查找方法</button></div>
  </form>
  <section aria-live="polite" aria-busy={loading}>
   {result.isError ? <p role="alert">方法库读取失败。 <button className="text-button" onClick={() => void result.refetch()}>重新读取</button></p>
    : loading ? <p role="status">正在查找方法…</p>
    : !items.length ? <div className="sample-empty"><strong>{query ? '没有找到匹配的方法' : '方法库还没有可展示的灵感'}</strong>
     <p>{query ? '可以换一个做法或设计目标再试，例如「区分口味」或「标题层级」。' : '素材通过审核后，有图片依据且允许展示的做法会出现在这里。'}</p></div>
    : <><h3 className="sample-result-title">{query ? '与问题相关的方法' : '已入库的方法'}（{items.length}）</h3>
     {items.map(m => <article className="sample-method library-method" key={m.id}>
      <p className="method-task">{m.task}</p><header className="sample-point-heading"><h4>{m.method}</h4>
      <span className="sample-verdict" data-action={m.evidence_count > 1 ? 'strengthen' : 'new'}>{m.evidence_count} 张依据图</span></header>
      <dl className="sample-guidance"><div><dt>适用条件</dt><dd>{m.applicability}</dd></div><div><dt>使用边界</dt><dd>{m.limitations}</dd></div></dl>
      <details className="sample-evidence"><summary>查看画面依据与原作品</summary>
       {m.evidence.map(e => <section key={e.asset_id}><strong>{e.title}</strong>
        <ul>{e.observations.map(o => <li key={o.id}>{o.text}</li>)}</ul>
        <a target="_blank" rel="noopener noreferrer" href={'/workbench/api/assets/' + encodeURIComponent(e.asset_id) + '/image'}>查看依据图</a>
        {safeUrl(e.url) && <> · <a target="_blank" rel="noopener noreferrer" href={safeUrl(e.url)}>打开原始来源</a></>}
        <small>审核版本 {e.revision} · {e.model === 'none' ? '编辑整理' : e.model}</small>
       </section>)}
       {m.evidence_count > m.evidence.length && <p>共 {m.evidence_count} 张依据图，此处列出前 {m.evidence.length} 张。</p>}
      </details>
     </article>)}</>}
  </section>
 </section>;
}
