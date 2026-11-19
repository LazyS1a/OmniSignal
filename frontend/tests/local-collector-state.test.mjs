import assert from 'node:assert/strict';
import test from 'node:test';
import { collectorErrorLabel, collectorStatus, lastRunLabel, shanghaiTime } from '../src/localCollectorState.ts';

const state = (patch = {}) => ({ source: 'huaban', protocol_version: 2, enabled: true, interval_minutes: 10,
  run_now: false, last_run: null, revision: 1, executor_connected: true, waiting_reason: 'ready', ...patch });

test('a reported ok does not hide failures or fabricate server import counts', () => {
  assert.equal(lastRunLabel({ status: 'ok', ingested: 0, ingest_failed: 7 }), '有处理失败');
  assert.equal(lastRunLabel({ status: 'ok', collected: 7 }), '已上报，入库数待核对');
  assert.equal(lastRunLabel({ status: 'ok', ingested: 0, duplicates: 7 }), '仅重复素材，无新增');
  assert.equal(lastRunLabel({ status: 'interrupted', ingested: 2 }), '任务已中断');
});

test('expired leases and disconnected executors do not appear healthy', () => {
  const active_run = { run_id: 'test', started_at: '2026-11-09T02:00:00Z', lease_expires_at: '2026-11-09T02:01:00Z' };
  assert.equal(collectorStatus(state({ active_run, waiting_reason: 'lease_expired' })).running, false);
  assert.equal(collectorStatus(state({ active_run, waiting_reason: 'lease_expired' })).label, '任务连接已中断');
  assert.equal(collectorStatus(state({ executor_connected: false })).label, '等待执行器接入');
  assert.equal(collectorStatus(state({ executor_connected: false, last_seen_at: '2026-11-09T02:00:00Z' })).label, '执行器离线');
});

test('source and global quota exhaustion both stop run actions, zero target means unlimited', () => {
  assert.equal(collectorStatus(state({ quota: { target: 500, used: 500, remaining: 0 } })).quotaExhausted, true);
  assert.equal(collectorStatus(state({ quota: { target: 500, used: 12, remaining: 488, source_remaining: 0 } })).quotaExhausted, true);
  assert.equal(collectorStatus(state({ quota: { target: 0, used: 12, remaining: null } })).quotaExhausted, false);
});

test('disabled state and pending claims remain distinct from active execution', () => {
  assert.equal(collectorStatus(state({ enabled: false, run_now: true })).label, '已暂停');
  assert.equal(collectorStatus(state({ run_now: true })).running, false);
  assert.equal(collectorStatus(state({ run_now: true })).label, '等待领取');
  assert.equal(collectorStatus(state({ waiting_reason: 'run_in_flight' })).running, true);
  assert.equal(collectorStatus(state({ waiting_reason: 'new_unknown_state' })).attention, true);
});

test('dates always display Shanghai time rather than the browser timezone', () => {
  assert.match(shanghaiTime('2026-11-08T16:06:00Z'), /11\/09\s+00:06/);
  assert.equal(shanghaiTime(null), '暂无记录');
  assert.equal(shanghaiTime('bad-time'), '时间未知');
});

test('unreadable collection rules are not presented as a confirmed prohibition', () => {
  assert.equal(collectorErrorLabel('robots_unavailable'), '未取得可读采集规则，尚未开始抓取');
  assert.equal(collectorErrorLabel('robots_denied'), '目标页面被采集规则禁止');
  assert.equal(collectorErrorLabel('robots_access_challenge'), '规则地址返回验证页');
});

test('browser installation, network failures and old undiagnosed results stay distinct', () => {
  assert.equal(collectorErrorLabel('browser_not_found'), '本机浏览器执行程序未找到');
  assert.equal(collectorErrorLabel('browser_network_error'), '浏览器请求网络失败');
  assert.equal(collectorErrorLabel('browser_unavailable'), '浏览器访问失败，具体原因尚未记录');
  assert.equal(lastRunLabel({ status: 'blocked', error: 'browser_network_error', ingested: 0 }), '等待访问恢复');
  assert.equal(collectorStatus(state({ last_run: { status: 'blocked', error: 'robots_unavailable' } })).label, '等待执行器领取');
});

test('unknown or malformed diagnostics cannot expose raw request details or prototype properties', () => {
  for (const error of ['token=private-fixture', 'toString', '__proto__', '<script>private</script>', null, {}, 403]) {
    assert.equal(collectorErrorLabel(error), '暂未识别故障，请查看运行日志');
  }
});
