// Production UI bundle, synthetic API fixtures, loopback only. No backend/model.
import assert from 'node:assert/strict';
import http from 'node:http';
import fs from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';

const frontend = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const checks = [], writes = [], errors = [], queries = [];
const check = (condition, name) => { assert.ok(condition, name); checks.push(name); };
const report = { day: '2026-11-11', timezone: 'Asia/Shanghai', new_unique_images: 17, source_entry_groups_touched: 8,
 independent_design_projects: null, effective_cases: null, first_qualified_events: 2, source_project_records: 42, unlinked_asset_records: 9,
 sources: [{ source_id: 'behance', new_unique_images: 17, retained_entry_groups_touched: 8, duplicate_import_receipts: 3,
 relationship_save_rate: 0.5, first_qualified_events: 2, source_project_records: 42, confirmed_source_projects: 7, qualification_states: { stale: 2 },
 discovered_projects: null, discovered_images: null, backlog_age_seconds: null, manifest_states: { partial: 3, unknown: 39 } }] };
let item = { id: 'project-one', revision: 5, hero_asset_id: 'a',
 source_project: { source_id: 'behance', source_url: 'javascript:alert(1)', identity_status: 'verified', item_kind: 'project', manifest: { coverage_state: 'partial' } },
 members: [{ asset_id: 'a', image_sha: 'a'.repeat(64), role: 'hero', title: '合成主图', thumbnail_url: 'javascript:alert(1)' },
 { asset_id: 'b', image_sha: 'b'.repeat(64), role: 'detail', title: '合成辅助图', thumbnail_url: '/workbench/api/synthetic-broken-image' }],
 qualification: { status: 'stale', qualified: false, checked_at: '2026-11-11T01:00:00Z' } };
let viewer = false, listFail = false, summaryFail = false, empty = false, conflict = false, holdSummary = false, releaseSummary;
const server = http.createServer(async (req, res) => {
 try {
  const p = new URL(req.url, 'http://127.0.0.1').pathname;
  const relative = p.startsWith('/workbench/assets/') ? `assets/${path.basename(p)}` : 'index.html';
  const contents = await fs.readFile(path.join(frontend, 'dist', relative));
  res.writeHead(200, { 'content-type': relative.endsWith('.js') ? 'text/javascript' : relative.endsWith('.css') ? 'text/css' : 'text/html' }); res.end(contents);
 } catch { res.writeHead(404); res.end(); }
});
let browser;
try {
 await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
 const base = `http://127.0.0.1:${server.address().port}`;
 browser = await chromium.launch({ headless: true, channel: process.env.SMOKE_BROWSER_CHANNEL || 'chrome' });
 const context = await browser.newContext({ viewport: { width: 1440, height: 1000 }, timezoneId: 'America/Los_Angeles' });
 const page = await context.newPage();
 page.on('pageerror', e => errors.push(e.message));
 await page.route('**/*', async route => {
  const req = route.request(), url = new URL(req.url());
  if (url.origin !== base) { errors.push('unexpected external request'); return route.abort(); }
  if (!url.pathname.startsWith('/workbench/api')) return route.continue();
  const p = url.pathname.replace('/workbench/api', '');
  if (p === '/synthetic-broken-image') return route.fulfill({ status: 404, body: '' });
  if (req.method() !== 'GET') {
   assert.ok(!viewer, 'viewer must not mutate');
   assert.equal(req.headers()['x-csrf-token'], 'synthetic-csrf');
   const body = req.postDataJSON(); writes.push({ p, body });
   assert.equal(body.expected_revision, item.revision);
   if (conflict) { conflict = false; return route.fulfill({ status: 409, json: { detail: 'D:/private/config-secret.json' } }); }
   if (p.endsWith('/roles')) {
    assert.deepEqual(body.roles, { a: 'overview', b: 'hero' });
    item = { ...item, revision: item.revision + 1, hero_asset_id: 'b', members: item.members.map(m => ({ ...m, role: body.roles[m.asset_id] || m.role })) };
   } else if (p.endsWith('/evaluate')) {
    assert.deepEqual(Object.keys(body), ['expected_revision']);
    item.qualification = { status: 'pending', qualified: false, checked_at: '2026-11-11T02:00:00Z', gates: { P0: { status: 'unknown', reasons: ['manifest_not_complete'] } } };
   } else throw new Error('unexpected mutation');
   return route.fulfill({ json: item });
  }
  let value = {};
  if (p === '/session') value = { authenticated: true, user: { actor: 'synthetic', role: viewer ? 'viewer' : 'operator' }, csrf_token: 'synthetic-csrf' };
  else if (p === '/summary') value = { counts: { assets: 0, accepted: 0, pending: 0, supplemental: 0 } };
  else if (p === '/operations/resource-manager' || p === '/backlog') return route.fulfill({ status: 503, json: {detail: 'fixture'} });
  else if (p === '/operations') value = { config: { revision: 1, stages: { collection: {}, analysis: {}, release: {} } }, runtime: {}, resources: {}, release_policy: {}, events: [] };
  else if (p === '/taxonomy') value = { groups: { industry: {}, medium: {}, task: {} } };
  else if (p === '/assets') value = { items: [], total: 0, page_size: 24 };
  else if (p === '/projects/summary') {
   queries.push({ p, day: url.searchParams.get('day') });
   if (holdSummary) { holdSummary = false; await new Promise(resolve => { releaseSummary = resolve; }); }
   if (summaryFail) return route.fulfill({ status: 503, json: { detail: 'D:/private/secret-config' } });
   value = { ...report, day: url.searchParams.get('day') || report.day };
  } else if (p === '/projects') {
   queries.push({ p, page: url.searchParams.get('page') });
   if (listFail) return route.fulfill({ status: 503, json: { detail: 'D:/private/secret-config' } });
   value = { items: empty ? [] : [item], total: empty ? 0 : 21, page_size: 20, page: Number(url.searchParams.get('page')) };
  } else if (p === '/projects/project-one') value = item;
  await route.fulfill({ json: value });
 });
 async function open() { await page.goto(`${base}/workbench/`); await page.getByRole('button', { name: '运行控制', exact: true }).click();
  if (!viewer) await page.getByRole('button', { name: '来源与交付核验', exact: true }).click(); }
 await open();
 await page.getByRole('heading', { name: '合成主图' }).waitFor();
 check(await page.locator('.project-metric strong').allTextContents().then(v => JSON.stringify(v) === JSON.stringify(['17','8','未知','未知'])), 'unknown-not-zero-four-metrics');
 check(await page.getByText(/不代表全库真实新增有效案例数/).isVisible(), 'first-events-not-total-effective-count');
 check(await page.getByText(/不按上方日报日期筛选/).isVisible(), 'inventory-not-day-cohort');
 await page.locator('.project-inventory summary').click();
 check(await page.getByText('发现项目 未知 · 发现图片 未知', { exact: true }).isVisible() && await page.getByText('积压年龄：未知', { exact: true }).isVisible(), 'missing-discovery-backlog-remain-unknown');
 check(await page.getByText(/部分图片 3/).isVisible(), 'manifest-state-inventory-visible');
 await page.locator('.project-inventory summary').click();
 check(await page.getByText('证据已变化 · 待重新核验').isVisible(), 'stale-visible');
 check((await page.locator('.project-verification').innerText()).includes('09:00'), 'check-time-is-shanghai-even-on-us-browser');
 await page.getByRole('img', { name: '图片暂不可用' }).nth(1).waitFor();
 check(await page.locator('.project-case a').count() === 0 && await page.locator('.project-thumb img').count() === 0, 'unsafe-url-and-broken-image-have-placeholders');
 await page.getByRole('combobox', { name: '合成主图 图片 2 角色' }).selectOption('hero');
 check(await page.getByRole('combobox', { name: '合成主图 图片 1 角色' }).inputValue() === 'overview', 'hero-swap-demotes-previous-to-valid-support-role');
 check(await page.getByRole('button', { name: '核验资格', exact: true }).isDisabled(), 'unsaved-role-blocks-evaluate');
 await page.getByRole('button', { name: '保存角色', exact: true }).click();
 await page.getByText('图片角色已保存，请重新核验项目资格。').waitFor();
 check(writes[0].body.expected_revision === 5, 'save-role-uses-current-revision-cas');
 await page.getByRole('button', { name: '核验资格', exact: true }).click();
 await page.getByText('核验已完成，请查看各项证据缺口。').waitFor();
 check(writes[1].body.expected_revision === 6, 'evaluate-after-save-uses-refreshed-revision');
 await page.locator('.project-gates summary').click();
 check(await page.getByText('图片集合尚未确认完整').isVisible(), 'gate-gap-is-readable');
 conflict = true;
 await page.getByRole('button', { name: '核验资格', exact: true }).click();
 await page.getByText('记录已发生变化，请刷新后重新确认。').waitFor();
 check(!(await page.locator('body').innerText()).includes('D:/private'), 'errors-do-not-expose-server-paths');
 await page.getByRole('button', { name: '下一页', exact: true }).click();
 await page.getByText('第 2 / 2 页').waitFor();
 check(queries.some(v => v.page === '2'), 'server-pagination');
 await page.getByLabel('统计日期', { exact: true }).fill('2026-11-10');
 await page.waitForFunction(() => !document.querySelector('.project-loading'));
 check(queries.some(v => v.day === '2026-11-10'), 'server-date-filter');
 const results = path.join(frontend, 'test-results', 'projects'); await fs.mkdir(results, { recursive: true });
 await page.evaluate(() => { document.activeElement?.blur(); window.scrollTo(0, 0); });
 await page.screenshot({ path: path.join(results, 'desktop.png'), fullPage: true });
 check(await page.getByRole('button', { name: '案例生产', exact: true }).count() === 0, 'project-production-removed-from-main-nav');
 const mutations = writes.length;
 const queryCount = queries.length;
 viewer = true; await open(); await page.getByRole('heading', { name: '运行控制中心' }).waitFor();
 check(await page.getByRole('button', { name: '来源与交付核验' }).count() === 0 && queries.length === queryCount, 'viewer-never-reads-project-diagnostics');
 check(await page.getByRole('button', { name: '核验资格', exact: true }).count() === 0 && await page.locator('.project-case select').count() === 0, 'viewer-has-no-edit-or-evaluate-controls');
 check(writes.length === mutations, 'viewer-never-mutates');
 viewer = false; await open(); await page.locator('.project-metrics').waitFor();
 empty = true; await page.getByRole('button', { name: '刷新数据' }).click(); await page.getByText('还没有项目案例记录').waitFor();
 check(true, 'empty-state');
 listFail = true; summaryFail = true; await page.getByRole('button', { name: '刷新数据' }).click();
 await page.getByRole('alert').nth(1).waitFor(); check(true, 'independent-summary-list-errors');
 listFail = false; summaryFail = false; empty = false; await page.getByRole('button', { name: '刷新数据' }).click();
 await page.getByRole('heading', { name: '合成辅助图' }).waitFor(); check(true, 'refresh-recovers-from-errors');
 holdSummary = true; await page.getByRole('button', { name: '刷新数据' }).click(); await page.getByText('正在读取来源日报…').waitFor();
 check(await page.getByRole('button', { name: '刷新数据' }).isDisabled(), 'loading-state-prevents-repeat-refresh');
 releaseSummary(); await page.locator('.project-metrics').waitFor();
 check(writes.every(v => /\/(roles|evaluate)$/.test(v.p)), 'no-model-publish-or-collection-mutation');
 check(errors.length === 0, 'no-browser-errors-or-external-requests');
 await fs.writeFile(path.join(results, 'checks.json'), JSON.stringify({ kind: 'synthetic-ui-contract', checks }, null, 2));
 console.log(`Passed ${checks.length} project UI checks. Synthetic loopback fixtures only.`);
} catch (error) { console.error(error); process.exitCode = 1; }
finally { if (releaseSummary) releaseSummary(); if (browser) await browser.close(); await new Promise(resolve => server.close(resolve)); }
