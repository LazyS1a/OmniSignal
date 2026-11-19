// Synthetic component UI verification. No real backend, credentials or jobs.
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'vite';
import react from '@vitejs/plugin-react';
import { chromium } from 'playwright';

const frontend = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const results = path.join(frontend, 'test-results', 'local-collector');
const states = Object.fromEntries(['huaban', 'zcool', 'behance'].map(source => [source, {
  source, protocol_version: 2, enabled: true, interval_minutes: 10, run_now: false, revision: 1,
  waiting_reason: 'not_due', executor_connected: true, last_seen_at: '2026-11-08T16:06:00Z', active_run: null,
  quota: { target: 500, used: 46, remaining: 454 },
  last_run: { status: 'ok', ingested: 4, duplicates: 1, ingest_failed: 0, finished_at: '2026-11-08T16:06:00Z' },
}]));
states.huaban.last_run = { ...states.huaban.last_run, ingested: 0, ingest_failed: 7 };
states.zcool.active_run = { run_id: 'synthetic-run', started_at: '2026-11-08T16:06:00Z', lease_expires_at: '2026-11-08T16:26:00Z', ingested: 2, duplicates: 3 };
states.zcool.waiting_reason = 'run_in_flight';
states.behance.executor_connected = false;
states.behance.waiting_reason = 'lease_expired';
let server, browser, conflictNext = false, viewer = false, unsupportedBehance = false;
let slowHuabanReads = false, huabanReads = 0, holdNextHuabanRead = false, releaseHeldRead, notifyHeldRead, heldReadDrained;
const controls = [], checks = [], errors = [];
function check(condition, label) { assert.ok(condition, label); checks.push(label); }
try {
  await fs.mkdir(results, { recursive: true });
  server = await createServer({ root: frontend, configFile: false, plugins: [react()], cacheDir: path.join(results, 'vite-cache'),
    server: { host: '127.0.0.1', port: 0 }, logLevel: 'error' });
  const fixtureHtml = async () => {
    const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"></head><body><div id="root"></div><script type="module">
import React from '/node_modules/.vite-not-used/react.js';
</script></body></html>`;
    const entry = html.replace("import React from '/node_modules/.vite-not-used/react.js';", `import React from 'react';
import {createRoot} from 'react-dom/client';
import LocalCollector from '/src/LocalCollector.tsx';
import {SessionQueries, useStatusQuery} from '/src/statusQueries.tsx';
function QuotaProbe() {
  const {data} = useStatusQuery('/local-agent/huaban');
  return React.createElement('output', {'data-testid':'shared-quota'}, data?.quota.used);
}
import SourceOverview from '/src/SourceOverview.tsx';
import '/src/style.css';
const operations={execution_kind:'local_agent',local_agent_enabled:true,executor_connected:true,plan_count:0,enabled_plan_count:0,last_collection_at:'2026-11-08T16:06:00Z',last_success_at:null,today:{imported:10},session:{label:'执行器已连接'},state:'ready',label:'等待下次检查',collection_evidence:{successful_runs:1,successful_days:1},quota:null};
createRoot(document.getElementById('root')).render(React.createElement(SessionQueries,null,React.createElement('main',{style:{padding:20}},${slowHuabanReads ? "React.createElement(QuotaProbe)," : ''}React.createElement(LocalCollector,{canEdit:${!viewer},revision:0}),React.createElement(SourceOverview,{sources:[{id:'huaban',label:'花瓣',category:'supplemental',description:'尚未配置浏览器',operations}]}))));`);
    return server.transformIndexHtml('/collector-test.html', entry);
  };
  await server.listen();
  const port = server.httpServer.address().port;
  browser = await chromium.launch({ headless: true, channel: process.env.SMOKE_BROWSER_CHANNEL || 'chrome' });
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, timezoneId: 'America/Los_Angeles' });
  const page = await context.newPage();
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/collector-test.html', async route => route.fulfill({ contentType: 'text/html', body: await fixtureHtml() }));
  await page.route('**/workbench/api/**', async route => {
    const url = new URL(route.request().url());
    const match = url.pathname.match(/\/local-agent\/(huaban|zcool|behance)(\/control)?$/);
    if (!match) throw new Error('Unexpected API request in synthetic UI harness');
    const source = match[1];
    if (source === 'behance' && unsupportedBehance) return route.fulfill({ status: 404, json: { detail: 'not found' } });
    if (source === 'huaban' && route.request().method() === 'GET') {
      huabanReads++;
      const snapshot = structuredClone(states[source]);
      if (holdNextHuabanRead) {
        holdNextHuabanRead = false;
        await new Promise(resolve => { releaseHeldRead = resolve; notifyHeldRead(); });
        try { await route.fulfill({ json: snapshot }); } finally { heldReadDrained(); }
        return;
      } else if (slowHuabanReads) await new Promise(resolve => setTimeout(resolve, 18_000));
      return route.fulfill({ json: snapshot });
    }
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON(); controls.push({ source, body });
      if (conflictNext) { conflictNext = false; states[source].revision++; return route.fulfill({ status: 409, json: { detail: 'conflict' } }); }
      assert.equal(body.expected_revision, states[source].revision);
      if ('interval_minutes' in body) states[source].interval_minutes = body.interval_minutes;
      if ('enabled' in body) states[source].enabled = body.enabled;
      if (body.action === 'run_now') states[source].run_now = true;
      states[source].revision++;
    }
    await route.fulfill({ json: states[source] });
  });
  await page.goto(`http://127.0.0.1:${port}/collector-test.html`);
  const huaban = page.getByRole('article', { name: '花瓣', exact: true });
  const zcool = page.getByRole('article', { name: '站酷', exact: true });
  const behance = page.getByRole('article', { name: 'Behance', exact: true });
  await huaban.getByText('有处理失败', { exact: true }).waitFor();
  check(await zcool.getByRole('button', { name: '站酷运行一次' }).isDisabled(), 'active-run-cannot-be-submitted-twice');
  check(await behance.getByText('任务连接已中断', { exact: true }).isVisible(), 'expired-lease-is-visible');
  check(await behance.getByRole('button', { name: 'Behance运行一次' }).isDisabled(), 'offline-executor-cannot-queue-run');
  check((await huaban.innerText()).includes('11/09 00:06'), 'explicit-shanghai-time-in-other-browser-timezone');
  check(await page.getByText('全来源今日新增 46 / 500 张', { exact: true }).isVisible(), 'shared-quota-not-tripled');
  check(await page.getByText('本机自动任务', { exact: true }).isVisible() && await page.getByText('0 个 / 0 个启用', { exact: true }).count() === 0, 'local-source-overview-not-mislabeled-as-no-plan');
  const interval = huaban.getByRole('spinbutton');
  await interval.fill('37');
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await page.waitForResponse(r => r.url().endsWith('/local-agent/huaban') && r.request().method() === 'GET');
  check(await interval.inputValue() === '37', 'refresh-preserves-unsaved-interval');
  await huaban.getByRole('switch').click();
  check(controls.at(-1).source === 'huaban' && !('interval_minutes' in controls.at(-1).body), 'toggle-does-not-save-draft-or-touch-other-sources');
  await huaban.getByRole('button', { name: '保存', exact: true }).click();
  check(states.huaban.interval_minutes === 37 && states.zcool.interval_minutes === 10, 'save-updates-only-selected-source');
  await huaban.getByRole('switch').click();
  const heldReadStarted = new Promise(resolve => { notifyHeldRead = resolve; });
  holdNextHuabanRead = true;
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await heldReadStarted;
  conflictNext = true;
  await huaban.getByRole('button', { name: '花瓣运行一次' }).click();
  await huaban.getByText(/设置已在别处更新/).waitFor();
  const afterConflict = controls.length;
  check(!states.huaban.run_now, 'conflict-does-not-queue-run');
  await huaban.getByRole('button', { name: '花瓣运行一次' }).click();
  await huaban.getByRole('button', { name: '花瓣运行一次' }).filter({ hasText: '已提交' }).waitFor();
  check(controls.length === afterConflict + 1 && states.huaban.run_now, 'explicit-retry-uses-refreshed-revision-once');
  // The application may abort the obsolete GET before the server returns it.
  const heldReadFinished = new Promise(resolve => { heldReadDrained = resolve; });
  releaseHeldRead();
  await heldReadFinished;
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  check(await huaban.getByRole('button', { name: '花瓣运行一次' }).filter({ hasText: '已提交' }).isVisible(), 'obsolete-read-cannot-overwrite-conflict-reload-or-control-result');
  await page.screenshot({ path: path.join(results, 'desktop.png'), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  check(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), '390px-no-horizontal-overflow');
  await page.screenshot({ path: path.join(results, 'mobile.png'), fullPage: true });
  viewer = true; unsupportedBehance = true;
  await page.reload();
  await page.getByText('当前服务还没有接入这个来源。', { exact: false }).waitFor();
  check(await page.getByRole('switch').count() === 0 && await page.getByRole('spinbutton').count() === 0, 'viewer-has-no-edit-controls');
  check(await huaban.getByText('最近一轮', { exact: true }).isVisible(), 'one-unavailable-source-does-not-hide-other-sources');
  viewer = false; unsupportedBehance = false; slowHuabanReads = true; huabanReads = 0;
  await page.reload();
  await huaban.getByText('正在读取', { exact: true }).waitFor();
  await huaban.getByText('有处理失败', { exact: true }).waitFor({ timeout: 25_000 });
  check(huabanReads === 1, 'response-slower-than-poll-interval-renders-without-overlapping-reads');
  check(await page.getByTestId('shared-quota').innerText() === '46', 'two-subscribers-share-one-get-and-both-see-the-result');
  slowHuabanReads = false;
  const refreshAfterSlow = page.waitForResponse(r => r.url().endsWith('/local-agent/huaban') && r.request().method() === 'GET');
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
  await refreshAfterSlow;
  check(huabanReads === 2, 'polling-resumes-after-slow-response');
  check(errors.length === 0, 'zero-browser-runtime-errors');
  await fs.writeFile(path.join(results, 'summary.json'), JSON.stringify({ status: 'passed', synthetic: true, checks }, null, 2));
  console.log(`Passed ${checks.length} synthetic local-collector UI checks.`);
} finally {
  if (browser) await browser.close();
  if (server) await server.close();
}
