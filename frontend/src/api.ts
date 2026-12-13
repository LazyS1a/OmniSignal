export type Purpose = 'brand' | 'conversion';
export type Status = 'accepted' | 'pending' | 'supplemental' | 'excluded';
export type Permission = 'allowed' | 'unknown' | 'denied';
export type Permissions = { display: Permission; analysis: Permission; export: Permission };
export type DesignAnalysis = { palette: string; typography: string; composition: string; hierarchy: string; imagery: string; reusable_ideas: string; applicability: string; limitations: string };
export type EvidenceKind = 'visual_observation' | 'analysis_inference';
export type ReviewedDesign = Record<keyof DesignAnalysis, { text: string; kind: EvidenceKind }>;
export type ReviewDraft = { source_job_id: string | null; summary_zh: string; design: ReviewedDesign };
export type TaxonomyGroup = 'industry' | 'medium' | 'task';
export type TaxonomyDraft = { tags: Record<TaxonomyGroup, string[]>; note: string };
export type ReviewedTaxonomy = TaxonomyDraft & { schema_version: number; taxonomy_version: string; asset_id: string; revision: number; sha256: string; reviewed_by: string; reviewed_at: string };
export type Taxonomy = { version: string; groups: Record<TaxonomyGroup, Record<string, { label: string; aliases: string[] }>> };
export type ReviewedAnalysis = ReviewDraft & { schema_version: number; asset_id: string; revision: number; sha256: string; reviewed_by: string; reviewed_at: string; model_version?: string; provenance: 'manual_human_review' | 'model_assisted_human_review' | 'assistant_editorial_review' | 'model_automated_review' };
export type Suggestion = { kind: string; purposes: Purpose[]; brand: string; reason: string; description: string; ocr_text: string; source_image_id: string; provenance: string; model_version?: string; design?: DesignAnalysis | ReviewedDesign; summary_zh?: string };
export type ProcessingGroup = 'waiting_analysis' | 'technical_failure' | 'quality_issue' | 'unclassified' | 'stale' | 'ready' | 'published';
export type QualityIssue = { code: string; field: string; severity: 'block' | 'warning'; evidence: string; action: string; message: string };
export type InspirationCard = { task: string; method: string; applicability: string; limitations: string; evidence_ids: string[] };
export type AnalysisDetails = {
 schema_version: number; skill_version: string; prompt_version: string; validator_version: string; job_id: string; model_version: string;
 source: { asset_id: string; revision: number; sha256: string; input_binding: string };
 profile: string; route_reason: string; observations: Array<{ id: string; field: string; text: string }>;
 source_statements: Array<{ text: string; source_quote: string }>; inferences: Array<{ field: string; text: string; evidence_ids: string[] }>;
 unknowns: string[]; inspiration_card: InspirationCard;
 quality: { status: 'passed' | 'needs_attention'; issues: QualityIssue[] };
};
export type AnalysisQuality = { status: 'passed' | 'needs_attention' | 'missing' | 'stale' | 'legacy'; profile?: string; issues: QualityIssue[]; inspiration_card?: InspirationCard; source_job_id?: string };
export type Session = { authenticated: boolean; user?: { actor: string; role: string }; csrf_token?: string; setup_required?: boolean };
export type SourceGroup = { source_id: string; url: string; is_work: boolean; images: Array<{ id: string; title: string }> };
export type Asset = {
 source_groups?: SourceGroup[];
 id: string; title: string; brand?: string; source_url?: string; image_url?: string; thumbnail_url?: string;
 width?: number; height?: number; status: Status; purposes: Purpose[]; kind: string; reason?: string;
 description?: string; ocr_text?: string; permissions: Permissions; revision: number; created_at?: string; project_id?: string; analysis_suggestion?: Suggestion; analysis_suggestion_revision?: number; analysis_suggestion_job_id?: string | null; reviewed_analysis?: ReviewedAnalysis; reviewed_analysis_status?: 'none' | 'current' | 'stale'; publication_status?: 'published' | 'withdrawn'; publication_use_status?: 'internal_policy' | 'stale' | 'original_permissions';
 reviewed_taxonomy?: ReviewedTaxonomy; reviewed_taxonomy_status?: 'none' | 'current' | 'stale';
 publication_target?: { kind: 'library' | 'unknown'; library_id?: string; label: string; status: 'not_published' | 'published' | 'withdrawn' | 'stale' | 'unavailable'; version?: string; delivered_revision?: number; has_published_history?: boolean; receipt_status: 'unconfirmed' };
 analysis_job_id?: string; analysis_status?: string; analysis_details?: AnalysisDetails | null; analysis_details_status?: 'none' | 'current' | 'missing' | 'stale'; analysis_quality?: AnalysisQuality; processing_group?: ProcessingGroup;
 audit?: Array<{ action?: string; actor?: string; at?: string; created_at?: string; reason?: string }>;
};
export type SourceOperations = {
 execution_kind?: 'local_agent'; local_agent_enabled?: boolean; executor_connected?: boolean;
 plan_count: number; enabled_plan_count: number; last_collection_at: string | null; last_success_at: string | null;
 today: { day: string | null; timezone: string; imported: number | null; scope: string };
 last_failure: { at: string | null; code: string; label: string } | null;
 session: { kind: string; state: string; label: string; checked_at: string | null; expires_at: string | null; reason_code: string | null };
 state: string; label: string; continuous_collection_verified: boolean | null;
 collection_evidence: { successful_runs: number; successful_days: number; level: string };
 quota: { global_remaining: number | null; source_target: number | null; source_used: number; source_remaining: number | null; allowed_remaining: number | null; quota_configured: boolean } | null;
 quota_error: string | null;
};
export type Source = { id: string; label: string; category: string; verified: boolean; description?: string; requires_credentials?: boolean; operations?: SourceOperations };
export type Plan = {
 id: string; name: string; source_id: string; enabled: boolean; revision: number;
 readiness: { state: string; label: string; reasons: string[] };
 last_run?: { status: string; started_at?: string; finished_at?: string; reason?: string; imported?: number } | null;
 counts: { fetched: number; accepted: number }; budget: { request_limit: number; used: number; period: string };
 interval_hours: number; next_run?: string | number; query?: string;
};
export type PlanCreateBody = { name: string; source_id: string; interval_hours: number; request_limit: number; query?: string };
export type Summary = { counts: { assets: number; pending: number; accepted: number; supplemental: number }; model?: { configured: boolean }; budget?: unknown };
export class ApiError extends Error { constructor(public status: number, message: string) { super(message); } }
let csrf = '';
export function setCsrf(value?: string) { csrf = value || ''; }
export async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
 const res = await fetch(`/workbench/api${path}`, { method, signal, ...(method === 'GET' && signal ? { cache: 'no-store' as const } : {}), credentials: 'same-origin', headers: { ...(body === undefined ? {} : { 'Content-Type': 'application/json' }), ...(method === 'GET' ? {} : { 'X-CSRF-Token': csrf }) }, body: body === undefined ? undefined : JSON.stringify(body) });
 const data = await res.json().catch(() => null);
 signal?.throwIfAborted();
 if (!res.ok) {
   if (res.status === 401 && path !== '/session') window.dispatchEvent(new Event('omni:session-expired'));
   const detail = typeof data?.detail === 'string' ? data.detail : '';
   const messages: Record<number, string> = { 401: '登录已失效，请重新登录。', 403: '当前账号没有执行此操作的权限。', 409: '内容已被其他操作更新，请刷新后再试。', 413: '图片过大，请使用较小的文件。', 429: '操作过于频繁或已达到今日预算，请稍后再试。' };
   throw new ApiError(res.status, detail && detail.length < 220 && !/traceback|password|token=|secret|api[_-]?key/i.test(detail) ? detail : messages[res.status] || '服务暂时未完成请求，请稍后重试。');
 }
 return data as T;
}
export function safeUrl(value?: string) { if (!value) return ''; try { const u = new URL(value, window.location.origin); return ['http:', 'https:'].includes(u.protocol) ? u.href : ''; } catch { return ''; } }
export const purposeLabel = { brand: '品牌广告', conversion: '促销与转化' };
export const statusLabel = { accepted: '已收录', pending: '待处理', supplemental: '补充参考', excluded: '已排除' };
export const permissionLabel = { allowed: '已允许', unknown: '待核实', denied: '不允许' };
export function dateLabel(value?: string | number) { if (!value) return '暂无记录'; const date = new Date(typeof value === 'number' && value < 100000000000 ? value * 1000 : value); return Number.isNaN(date.getTime()) ? '暂无记录' : date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }); }
