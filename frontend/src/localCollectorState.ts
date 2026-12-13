export type CollectorRun = {
  status: string; feed_pins?: number; fresh_pins?: number; collected?: number;
  metrics?: { preupload_holds?: number };
  ingested?: number; duplicates?: number; import_requests?: number; ingest_failed?: number;
  duration_seconds?: number; finished_at?: string; reported_at?: string; error?: string;
};
export type CollectorState = {
  source: string; protocol_version?: number; enabled: boolean; interval_minutes: number; run_now: boolean;
  last_run: CollectorRun | null; revision: number; updated_at?: string;
  last_seen_at?: string | null; executor_connected?: boolean; waiting_reason?: string;
  last_new_receipt_at?: string | null; retry_after_seconds?: number;
  active_run?: null | { run_id: string; started_at: string; lease_expires_at: string; ingested?: number; duplicates?: number };
  quota?: { target: number; used: number; remaining: number | null; source_target?: number | null; source_remaining?: number | null; reservation_waiting?: boolean; reservation_release_at?: string | null; reserved_for_other_sources?: number };
};

export function shanghaiTime(value?: string | null): string {
  if (!value) return '暂无记录';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '时间未知' : date.toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  });
}

export function lastRunLabel(run?: CollectorRun | null): string {
  if (!run) return '尚未运行';
  const labels: Record<string, string> = {
    failed: '本轮失败', partial: '部分完成', skipped: '本轮跳过', blocked: '等待访问恢复',
    quota_exhausted: '额度已用完', interrupted: '任务已中断', paused: '已暂停',
  };
  if ((run.ingest_failed ?? 0) > 0 && run.status === 'ok') return '有处理失败';
  if (labels[run.status]) return labels[run.status];
  if (run.status !== 'ok') return '结果待核对';
  if (typeof run.ingested !== 'number') return '已上报，入库数待核对';
  if (run.ingested > 0) return '已完成入库';
  return (run.duplicates ?? 0) > 0 ? '仅重复素材，无新增' : '本轮无新增';
}

const collectorErrors = new Map<string, string>([
  ['robots_unavailable', '未取得可读采集规则，尚未开始抓取'],
  ['robots_denied', '目标页面被采集规则禁止'],
  ['robots_access_challenge', '规则地址返回验证页'],
  ['robots_network_error', '规则读取网络失败'],
  ['browser_not_found', '执行器缺少浏览器程序'],
  ['browser_timeout', '浏览器访问超时'],
  ['browser_network_error', '浏览器请求网络失败'],
  ['browser_response_invalid', '浏览器返回格式无效'],
  ['browser_process_failed', '浏览器执行失败'],
  ['browser_error_page', '浏览器加载了错误页'],
  ['browser_unavailable', '浏览器访问失败，具体原因尚未记录'],
  ['access_denied', '目标网站拒绝访问'],
  ['pipeline_recovery_pending', '图片任务仍待恢复或核对回执'],
  ['preupload_hold_access_denied', '旧图上传前被拒绝访问，等待核实来源权限'],
  ['preupload_hold_source_access_or_validation_failure', '旧图上传前访问或验证失败，等待核实影响范围'],
  ['preupload_hold_source_rate_limited', '来源限制了请求，任务已保留，等待解除限流'],
  ['source_rate_limited', '来源限制了请求'],
  ['challenge', '需要完成网站验证'],
  ['identity_conflict', '作品身份不一致，已停止入库'],
  ['response_too_large', '响应超过本轮限额'],
]);

export function collectorErrorLabel(error: unknown): string {
  // Unknown server diagnostics may contain private request data; never echo them.
  return (typeof error === 'string' && collectorErrors.get(error)) || '暂未识别故障，请查看运行日志';
}

export function collectorStatus(state: CollectorState | null) {
  const quotaExhausted = state?.quota?.remaining === 0 || state?.quota?.source_remaining === 0 || state?.waiting_reason === 'quota_exhausted';
  const view = (label: string, detail: string, attention = false, running = false) => ({ label, detail, attention, running, quotaExhausted });
  if (!state) return view('正在读取', '正在核对采集状态。');
  if (!state.enabled) return view('已暂停', state.active_run ? '暂停已生效，等待正在执行的请求收尾。' : '开启后按设定间隔检查新素材。');
  if (state.waiting_reason === 'lease_expired') return view('任务连接已中断', '等待执行器重新连接并恢复任务。', true);
  if (state.active_run || state.waiting_reason === 'run_in_flight') return view('采集中', '当前任务完成后再安排下一轮。', false, true);
  if (state.waiting_reason === 'source_share_reserved' || state.quota?.reservation_waiting) return view('等待共享名额释放', `正在给其他来源预留采集机会，${shanghaiTime(state.quota?.reservation_release_at)} 释放未用名额。`);
  if (quotaExhausted) return view('今日额度已用完', '额度按北京时间每日更新。');
  if (!state.executor_connected) return view(state.last_seen_at ? '执行器离线' : '等待执行器接入', '请检查该来源的执行器服务及其到工作台的网络连接。', true);
  if (state.run_now) return view('等待领取', '已提交单轮任务，执行器会自动领取。');
  if (state.waiting_reason === 'not_due') return view('等待下次检查', `按每 ${state.interval_minutes} 分钟检查新素材。`);
  if (state.waiting_reason === 'ready') return view('等待执行器领取', '连接正常，下一次轮询会检查新素材。');
  return view('状态待核对', '执行器已连接，等待服务返回明确运行状态。', true);
}
