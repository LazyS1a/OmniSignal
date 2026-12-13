// Real local API, real reviewed binding and real feedback receipt. Only inference is a stub.
import { chromium } from 'playwright';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import assert from 'node:assert/strict';

const frontend=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..'), repo=path.dirname(frontend);
const root=await fs.mkdtemp(path.join(os.tmpdir(),'omni-emergence-ui-'));
const secret=crypto.randomBytes(24).toString('hex');
const server=spawn(process.env.SMOKE_PYTHON||'python3',['tests/emergence_ui_server.py'],{cwd:repo,env:{...process.env,
 PYTHONPATH:path.join(repo,'src'), SMOKE_ROOT:root, SMOKE_FRONTEND:path.join(frontend,'dist'), SMOKE_PASSWORD:secret}});
server.stderr.pipe(process.stderr);
let browser;
try {
 const reader=createInterface({input:server.stdout});
 const port=await Promise.race([once(reader,'line').then(([line])=>Number(line)),
  once(server,'exit').then(()=>{throw Error('test API exited before startup')})]);
 assert(port>0);
 browser=await chromium.launch({channel:process.env.SMOKE_BROWSER_CHANNEL||'chrome',headless:true});
 const page=await browser.newPage({viewport:{width:1440,height:960}});
 const errors=[];page.on('pageerror',error=>errors.push(error.message));
 await page.goto('http://127.0.0.1:'+port+'/workbench/');
 await page.getByLabel('账号',{exact:true}).fill('designer');
 await page.getByLabel('密码',{exact:true}).fill(secret);
 await page.getByRole('button',{name:'登录工作台'}).click();
 await page.getByRole('button',{name:'灵感涌现'}).click();
 const modal=page.getByRole('dialog');
 const pending = modal.getByRole('button',{name:'待验证灵感',exact:true});
 const questions = modal.getByRole('button',{name:'持续追问',exact:true});
 await questions.click();
 await modal.getByText('遮住主色以后还能分辨口味吗？').waitFor();
 await modal.getByText('只露出容器轮廓的货架图').waitFor();
 await modal.getByText('等待新素材',{exact:true}).waitFor();
 await pending.click();
 await modal.getByText('新增的设计选择',{exact:true}).waitFor();
 await modal.getByText('怎样验证',{exact:true}).first().waitFor();
 await modal.getByText('讨论示例 · 四册书的书脊',{exact:true}).click();
 await modal.getByText('来自项目讨论，尚未试作。').waitFor();
 await modal.getByRole('button',{name:'有应用支持',exact:true}).click();
 await modal.getByText('还没有获得应用支持的灵感').waitFor();
 assert.equal(await modal.getByText('讨论示例 · 四册书的书脊').count(),0);
 await pending.click();
 await modal.getByRole('button',{name:/查看边界与依据/}).click();
 await modal.getByText('对照原整理卡',{exact:true}).click();
 await modal.getByText('还没有可引用的应用反馈。').waitFor();
 assert(await modal.getByRole('link',{name:/合成测试包装/}).count()===1);
 const folder=path.join(frontend,'test-results','emergence');await fs.mkdir(folder,{recursive:true});
 await modal.screenshot({path:path.join(folder,'hypothesis.png')});
 await modal.getByText('记录应用反馈',{exact:true}).click();
 await modal.getByLabel('这次应用的结果').selectOption('limited');
 await modal.getByLabel('任务与约束（选填）').fill('合成验证 · 横幅裁切');
 await modal.getByLabel('你观察到了什么？（选填）').fill('接触点不再可见');
 const receipt=page.waitForResponse(r=>r.url().endsWith('/emergence/feedback') && r.request().method()==='POST');
 await modal.getByRole('button',{name:'提交反馈'}).click();
 assert.equal((await (await receipt).json()).duplicate,false);
 await modal.getByText(/已记录对第 1 版的反馈/).waitFor();
 await modal.getByLabel('你想解决什么设计问题？').fill('液压阀门');
 await modal.getByRole('button',{name:'查找假设'}).click();
 await modal.getByText('没有匹配的设计假设').waitFor();
 await page.route('**/emergence/methods?**',r=>r.fulfill({status:503,json:{detail:'测试读取失败'}}));
 await modal.getByLabel('你想解决什么设计问题？').fill('');
 await modal.getByRole('button',{name:'查找假设'}).click();
 await modal.getByRole('alert').waitFor();
 assert.equal(await modal.getByText('维持容器与标题的距离',{exact:true}).count(),0);
 await page.unroute('**/emergence/methods?**');
 await modal.getByRole('button',{name:'重新读取'}).click();
 await modal.getByRole('button',{name:/查看边界与依据/}).waitFor();
 await modal.getByRole('button',{name:'五图小样'}).click();
 await modal.getByRole('heading',{name:'灵感点（2）'}).waitFor();
 await modal.getByRole('button',{name:'整理做法'}).click();
 await modal.getByRole('heading',{name:/已入库的方法/}).waitFor();
 await modal.getByRole('button',{name:'关闭',exact:true}).click();
 await page.getByRole('button',{name:'运行控制',exact:true}).click();
 await page.getByRole('button',{name:'涌现任务',exact:true}).click();
 await page.getByRole('heading',{name:'接入检查'}).waitFor();
 await page.getByText('已有可用的整理卡',{exact:true}).waitFor();
 await page.getByText('桌面读取已开启',{exact:true}).waitFor();
 await page.getByText('遮住主色以后还能分辨口味吗？').waitFor();
 await page.getByText('已完成 · 正式运行').waitFor();
 assert.equal(await page.getByRole('heading',{name:'最近 30 条任务的输出用量'}).count(),0);
 // Only the statistics panel uses a controlled receipt summary. The real
 // server excludes the injected test provider from production statistics.
 await page.route('**/emergence/runs',async route=>{
  const response=await route.fetch();
  await route.fulfill({response,json:{...await response.json(),output_stats:[
   {lane:'shadow',prompt:'emergence-discovery-1',model:'demo',samples:20,mean:230,p95:410,truncated:2}
  ]}});
 });
 await page.getByRole('button',{name:'素材库',exact:true}).click();
 await page.getByRole('button',{name:'运行控制',exact:true}).click();
 await page.getByRole('button',{name:'涌现任务',exact:true}).click();
 await page.getByText(/平均 230 tokens，P95 为 410 tokens。.*2 次达到上限后截断/).waitFor();
 await page.unroute('**/emergence/runs');
 const restricted=await page.evaluate(async()=>{
  const api='/workbench/api', current=await (await fetch(api+'/session')).json();
  const {items}=await (await fetch(api+'/assets?status=accepted')).json();
  return (await fetch(api+'/assets/'+items[0].id+'/review',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':current.csrf_token},
   body:JSON.stringify({expected_revision:items[0].revision,status:'excluded'})})).status;
 });
 assert.equal(restricted,200);
 await page.getByRole('button',{name:'素材库',exact:true}).click();
 await page.getByRole('button',{name:'灵感涌现',exact:true}).click();
 await modal.getByText('还没有可展示的设计假设').waitFor();
 await questions.click();
 await modal.getByText('还没有可展示的问题').waitFor();
 assert.equal(await modal.getByText('遮住主色以后还能分辨口味吗？').count(),0);
 assert.deepEqual(errors,[]);
 console.log('Desktop integration passed: retrieval, source, real feedback, no match, read failure, retry, existing index, sample, operations, immediate withdrawal and empty library.');
} finally {
 await browser?.close();
 if(server.exitCode===null){const ended=once(server,'exit');server.kill();await ended;}
 await fs.rm(root,{recursive:true,force:true});
}
