import { useState } from 'react';
import EmergenceLibrary from './EmergenceLibrary';
import InspirationLibrary from './InspirationLibrary';
import Modal from './Modal';
import { safeUrl } from './api';
import { useStatusQuery } from './statusQueries';
import './InspirationSample.css';

type Variant = { name: string; colour?: string; illustration?: string };
type SampleImage = { id: string; work: string; title: string; url: string; observation: string; variants?: Variant[] };
type Work = { title: string; url: string; author: string };
type Method = {
 id: string; cue: 'colour' | 'illustration'; method: string; applicability: string; limitation: string;
 evidence: Array<{ image_id: string; carrier: string; anchor: string }>;
};
type Decision = { image_id: string; changes: Array<{ action: 'new' | 'strengthen' | 'archive'; method_id: string | null; reason: string }> };
type Preview = {
 question: string; works: Record<string, Work>; images: SampleImage[];
 selected: string[]; methods: Method[]; decisions: Decision[];
};
const labels = { new: '新增', strengthen: '补强', archive: '归档' };
const swatches: Record<string, string> = { 橙: '#df842f', 红: '#d94852', 绿: '#4a8961', 粉红: '#e899ad', 黄: '#efc545', 紫: '#9977ba' };

function InsightPoint({ method, images, works, decisions }: {
 method: Method; images: Map<string, SampleImage>; works: Record<string, Work>; decisions: Decision[];
}) {
 const evidence = method.evidence.map(e => ({ ...e, image: images.get(e.image_id)! }));
 // Demonstrate one work at a time. Two close-ups may jointly support this example.
 const first = evidence[0];
 const example = evidence.filter(e => e.image.work === first.image.work && e.carrier === first.carrier && e.anchor === first.anchor);
 const variants = new Map(example.flatMap(e => (e.image.variants ?? []).filter(v => v[method.cue]).map(v => [v.name, v] as const)));
 const colour = method.cue === 'colour';
 const added = evidence.filter(e => decisions.some(d => d.image_id === e.image.id &&
  d.changes.some(c => c.method_id === method.id && c.action === 'strengthen')));
 const strengthened = added.length > 0;
 return <article className="sample-method">
  <header className="sample-point-heading"><h4>{method.method}</h4>
   <span className="sample-verdict" data-action={strengthened ? 'strengthen' : 'new'}>{strengthened ? '有补强' : '新增'}</span>
  </header>
  {variants.size > 0 && <figure className="sample-example">
   <figcaption><strong>{works[first.image.work].title}</strong><span>固定项 · {first.anchor}</span></figcaption>
   <table className="sample-comparison" aria-label={colour ? '口味配色对照' : '原料图与口味名对照'}>
    <tbody><tr><th scope="row">{colour ? '口味色示意' : '水果图案'}</th>
     {Array.from(variants.values(), v => <td key={v.name}>{colour
      ? <span className="sample-colour"><i style={{ backgroundColor: swatches[v.colour!] }} aria-hidden="true" />{v.colour}</span>
      : <span className="sample-ingredient">{v.illustration}</span>}</td>)}
    </tr><tr><th scope="row">口味名</th>
     {Array.from(variants.keys(), name => <td key={name} lang="en">{name}</td>)}
    </tr></tbody>
   </table>
  </figure>}
  <dl className="sample-guidance">
   {added.map(e => <div key={e.image.id}><dt>补强依据</dt><dd>{works[e.image.work].title} 的{e.anchor}固定，变化项为{e.carrier}。</dd></div>)}
   <div><dt>适用条件</dt><dd>{method.applicability}</dd></div>
   <div><dt>使用边界</dt><dd>{method.limitation}</dd></div>
  </dl>
  <details className="sample-evidence"><summary>查看依据与原作品（{evidence.length} 张图）</summary>
   <ul>{evidence.map(({ image, anchor, carrier }) => <li key={image.id}>
    <span>{anchor} · {carrier}</span>
    <a href={safeUrl(image.url)} target="_blank" rel="noopener noreferrer">依据图 · {image.title}</a>
    <a href={safeUrl(works[image.work].url)} target="_blank" rel="noopener noreferrer">原作品 · {works[image.work].title}</a>
   </li>)}</ul>
  </details>
 </article>;
}

export default function InspirationSample({ onClose, canEdit }: { onClose: () => void; canEdit: boolean }) {
 const [view, setView] = useState<'emergence'|'index'|'sample'>('emergence');
 const example = view === 'sample';
 const [selection, setSelection] = useState<string[] | null>(null);
 const path = '/inspiration-sample' + (selection === null ? '' : '?images=' + encodeURIComponent(selection.join(',')));
 const result = useStatusQuery<Preview>(path, {enabled: example});
 const data = result.data;
 const chosen = selection ?? data?.selected ?? [];
 const images = new Map(data?.images.map(image => [image.id, image]));
 return <Modal title="灵感涌现" onClose={onClose} wide>
  <nav className="method-nav" aria-label="灵感视图">
   <button aria-pressed={view === 'emergence'} onClick={() => setView('emergence')}>设计假设</button>
   <button aria-pressed={view === 'index'} onClick={() => setView('index')}>整理做法</button>
   <button aria-pressed={example} onClick={() => setView('sample')}>五图小样</button>
  </nav>
  {view === 'emergence' ? <EmergenceLibrary canEdit={canEdit} /> : !example ? <InspirationLibrary /> : <div className="modal-body sample-preview">
   {result.isError && <div role="alert">灵感涌现读取失败。 <button className="text-button" onClick={() => void result.refetch()}>重试</button></div>}
   {!data && !result.isError && <p role="status">正在读取参考图…</p>}
   {data && <>
    <h3 className="sample-question">{data.question}</h3>
    <div className="sample-columns">
     <fieldset className="sample-inputs"><legend>选择参考图</legend>
      <p className="sample-note">勾选图片，比较已标注的画面。</p>
      {Object.entries(data.works).map(([id, work]) => <div className="sample-work" key={id} role="group" aria-label={work.title}>
       <strong>{work.title}</strong>
       {data.images.filter(image => image.work === id).map(image => <label key={image.id}>
        <input type="checkbox" checked={chosen.includes(image.id)} onChange={e => {
         const next = e.target.checked ? [...chosen, image.id] : chosen.filter(key => key !== image.id);
         setSelection(data.images.map(i => i.id).filter(key => next.includes(key)));
        }} />{image.title}
       </label>)}
      </div>)}
     </fieldset>
     <section className="sample-results" aria-live="polite" aria-busy={result.isPlaceholderData}>
      {result.isPlaceholderData ? <p>正在比较所选图片…</p> : <>
       <h3 className="sample-result-title">灵感点（{data.methods.length}）</h3>
       {!data.methods.length && <p className="sample-empty">{chosen.length ? '所选图片缺少口味对照，本次判断为归档。' : '选择参考图后可查看灵感点。'}</p>}
       {data.methods.map(method => <InsightPoint key={method.id} method={method} images={images} works={data.works} decisions={data.decisions} />)}
       {data.decisions.length > 0 && <details className="sample-decisions"><summary>查看逐图判断（{data.decisions.length} 张）</summary>
        {data.decisions.map(d => {
         const image = images.get(d.image_id)!, work = data.works[image.work];
         return <article key={image.id}><h4>{work.title} · {image.title}</h4>
          <p>{image.observation}</p>
          <ul>{d.changes.map(change => <li key={change.method_id || 'archive'}><strong>{labels[change.action]}</strong>　{change.reason}</li>)}</ul>
          <a href={safeUrl(image.url)} target="_blank" rel="noopener noreferrer">核对原图</a> · <a href={safeUrl(work.url)} target="_blank" rel="noopener noreferrer">{work.author} 的原作品</a>
         </article>;
        })}
       </details>}
      </>}
     </section>
    </div>
   </>}
  </div>}
 </Modal>;
}
