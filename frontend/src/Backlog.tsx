import { useStatusQuery } from './statusQueries';
import { dateLabel } from './api';
import './Backlog.css';

type QueueAge = { count: number; measured_count: number; invalid_timestamp_count: number; future_timestamp_count: number; oldest_seconds: number | null; median_seconds: number | null; p95_seconds: number | null; over_24h_count: number; basis: string };
type Snapshot = { observed_at: string; scope: string; metrics: Record<string, { count: number | null; unit: string; basis: string }>; analysis_unqueued_assets: number; analysis_remote_unknown: number | null; storage_inconsistent_assets: number; analysis_queue_age?: QueueAge | null };
function duration(seconds: number | null | undefined) {
 if (seconds == null || !Number.isFinite(seconds)) return '待核验';
 if (seconds < 60) return '不足 1 分钟';
 if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟`;
 return `${Math.floor(seconds / 3600)} 小时 ${Math.floor(seconds % 3600 / 60)} 分钟`;
}
const labels: Record<string, string> = { download_waiting: '待下载', upload_waiting: '待上传', upload_unknown: '上传结果未知', analysis_waiting: '待分析', analysis_running: '分析运行中', quality_waiting: '待质量审核', publication_waiting: '待发布', receiver_waiting: '待 DeepFlare 接收' };
export default function Backlog() {
 const { data, isError: error, refetch } = useStatusQuery<Snapshot>('/backlog');
 return <details className="backlog"><summary>生产积压 · 各环节任务状态</summary><div className="backlog-head"><span>{data ? `快照 ${dateLabel(data.observed_at)}` : '正在读取'}</span><button className="text-button" onClick={() => void refetch()}>刷新</button></div>{error && <p role="alert">状态读取失败，已有快照可能过期，请刷新。</p>}<div className="backlog-grid">{Object.entries(labels).map(([key, label]) => { const m = data?.metrics[key]; return <div key={key}><span>{label}</span><strong>{m?.count == null ? '待核验' : `${m.count} ${m.unit}`}</strong><small>{m?.basis || '尚未取得快照'}</small></div>; })}</div>{data?.analysis_queue_age && <div className="backlog-age"><strong>分析排队时长</strong>{data.analysis_queue_age.count === 0 ? <p>当前没有排队中的分析任务。</p> : <><p>最久 {duration(data.analysis_queue_age.oldest_seconds)} · 中位数 {duration(data.analysis_queue_age.median_seconds)} · P95 {duration(data.analysis_queue_age.p95_seconds)} · 达到 24 小时 {data.analysis_queue_age.over_24h_count} 项</p><small>已计时 {data.analysis_queue_age.measured_count}／{data.analysis_queue_age.count} 项；时间缺失或无效 {data.analysis_queue_age.invalid_timestamp_count} 项；时间在未来 {data.analysis_queue_age.future_timestamp_count} 项。</small></>}<small>{data.analysis_queue_age.basis}</small></div>}{data && <p className="muted">{data.scope} 未排队素材 {data.analysis_unqueued_assets} 张；模型远端结果待确认 {data.analysis_remote_unknown ?? '未知'} 项；存储版本异常 {data.storage_inconsistent_assets} 张。单次快照不能证明持续无积压。</p>}</details>;
}
