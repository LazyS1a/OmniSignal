"""Compose a local evidence dashboard; never fetches, schedules or writes business data."""
import argparse
from datetime import datetime, timezone
import html
import json
import math
from pathlib import Path


def metric(label, value, unit, basis, observed):
    if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or value < 0):
        raise ValueError('invalid_metric')
    return dict(label=label,value=value,unit=unit,basis=basis,observed_at=observed)


def compose(omni, analysis, receiver, infrastructure):
    stamp=omni.get('observed_at');day=omni.get('day')
    metrics=[
        metric('Discovery · 新发现项目',None,'项目','缺少独立发现事件，不能用入库来源条目代替',stamp),
        metric('Collection · 新增唯一图片',omni.get('new_unique_images'),'张',f'北京时间 {day} 全库首次保留 SHA / 采集来源口径',stamp),
        metric('Project · 独立设计项目',omni.get('independent_design_projects'),'项目','跨来源独立项目仍待别名核验',stamp),
        metric('Analysis · 有效分析',None,'案例','模型完成不等于质量有效；固定评测与人工评分未完成',analysis.get('generated_at')),
        metric('Quality · 首次合格事件',omni.get('first_qualified_events'),'事件',f'北京时间 {day} 首次资格事件，不代表当前有效库存',stamp),
        metric('Release · 已签名合格项目',None,'项目','现有交付仍为图片协议，不推算项目签名数量',stamp),
        metric('Delivery · 实际新增接收',receiver.get('daily_received'),'张',f"北京时间 {receiver.get('receipt_day')} 首次成功接收 SHA，未与今日采集队列逐项归因",receiver.get('generated_at')),
        metric('Usage · 完成真实设计任务',None,'任务','未执行真实业务验收，检索请求数不能替代使用成效',receiver.get('generated_at')),
    ]
    return {'schema_version':1,'generated_at':datetime.now(timezone.utc).isoformat(),
        'mode':'local_readonly_evidence_snapshot','metrics':metrics,
        'supporting':{'source_project_records':omni.get('source_project_records'),
            'analysis_window':analysis.get('window'),'analysis_cohort':analysis.get('cohort'),
            'search_probes':len(receiver.get('queries',[])),
            'checked_case_details':len(receiver.get('cases',[])),
            'dangling_references':sum(x.get('dangling_references',0) for x in receiver.get('cases',[])),
            'human_reviewed':receiver.get('human_reviewed'),'assistant_quality':receiver.get('assistant_answer_quality'),
            'disk_free_bytes':infrastructure.get('disk',{}).get('free'),
            'cpu_samples':infrastructure.get('samples',[]),'runtime_audit':infrastructure.get('runtime_recent_200')},
        'limitations':['不同指标采用明确独立的时间窗口，不相除推算整条流水线转化率。',
            '未知显示未知，不当成零；无模型调用、任务调度或生产数据写入。',
            '这是本地证据快照，不是已部署的实时监控页面。']}


def render(report):
    e=lambda x:html.escape(str(x),quote=True)
    cards=''.join('<article><h2>'+e(m['label'])+'</h2><strong>'+('未知' if m['value'] is None else e(m['value']))+'</strong> '+e(m['unit'])+'<p>'+e(m['basis'])+'</p><small>'+e(m['observed_at'] or '观测时间未知')+'</small></article>' for m in report['metrics'])
    return '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Omni 能力交付快照</title><style>body{font:16px system-ui;background:#f6f5fa;color:#282337;max-width:1120px;margin:36px auto;padding:20px}h1{font-size:30px}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:16px}article{background:white;padding:20px;border-radius:14px;border:1px solid #ddd6f2}h2{font-size:16px}strong{font-size:32px;color:#6540c8}p,small{color:#625b72}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:white;padding:20px}</style><h1>Omni · 能力交付快照</h1><p>'+e(report['generated_at'])+' · 本地只读报告，非实时页面</p><main>'+cards+'</main><h2>口径与限制</h2><ul>'+''.join('<li>'+e(x)+'</li>' for x in report['limitations'])+'</ul><details><summary>辅助运行证据</summary><pre>'+e(json.dumps(report['supporting'],ensure_ascii=False,indent=2))+'</pre></details></html>'


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ('omni','analysis','receiver','infrastructure','output'):p.add_argument('--'+name,required=True,type=Path)
    a=p.parse_args();inputs=[a.omni,a.analysis,a.receiver,a.infrastructure]
    if a.output.suffix!='.json' or any(a.output.resolve()==x.resolve() for x in inputs):raise ValueError('invalid_output')
    target=a.output.with_suffix('.html')
    if a.output.exists() or target.exists():raise ValueError('output_exists')
    values=[]
    for path in inputs:
        if path.stat().st_size>10_000_000:raise ValueError('report_too_large')
        v=json.loads(path.read_text(encoding='utf-8'));assert isinstance(v,dict);values.append(v)
    report=compose(*values)
    with a.output.open('x',encoding='utf-8') as f:json.dump(report,f,ensure_ascii=False,indent=2,allow_nan=False)
    with target.open('x',encoding='utf-8') as f:f.write(render(report))
    print(json.dumps({'written':True,'metrics':len(report['metrics']),'network_calls':0}))


if __name__=='__main__':main()
