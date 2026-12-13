import { safeUrl, type SourceGroup } from './api';

export default function SourceReferences({ assetId, groups }: { assetId: string; groups?: SourceGroup[] }) {
 return <>{groups?.map(group => <div key={group.url}>
  {safeUrl(group.url) && <a className="source-link" href={safeUrl(group.url)} target="_blank" rel="noopener noreferrer">
   {group.is_work ? '查看原作品' : '查看原始来源'} · {new URL(safeUrl(group.url)).hostname}
  </a>}
  {group.images.length > 0 && <details className="insights-evidence">
   <summary>同来源图片（{group.images.length}）</summary>
   <ul>{group.images.map(image => <li key={image.id}><a className="text-button" target="_blank" rel="noopener noreferrer" href={`/workbench/api/assets/${encodeURIComponent(assetId)}/sources/${encodeURIComponent(image.id)}/image`}>{image.title || '查看图片'}</a></li>)}</ul>
  </details>}
 </div>)}</>;
}
