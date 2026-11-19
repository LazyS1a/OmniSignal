# 固定十题离线评测包 · 2026-11-13

复用原题库 `analysis-quality-v12-10questions.json` 的 Q01–Q10，不另起一套题号。新增可运行的自有合成 fixture、空评分模板和只读汇总器。**交付的是评测工具与离线演练，不是十题真人验收已通过。**

## 文件与运行

- `tests/fixtures/design_evaluation_1k/cases.json`：十题输入、现有 job/asset/revision/SHA/case 绑定字段与机器检查预期。
- 同目录 PNG：12 个图片引用，其中 Q09 故意复用 Q01 图像字节但使用不同 case/asset 身份，检验同图不能继承跨项目评分。图片是自有几何测试图，不冒充真实包装/广告案例，不用于评价视觉模型审美。
- `design-evaluation-1k-score-template.json`：十题均 scorecard=null，附项目完整性、检索可用性评分及证据槽位，全部未测。
- `scripts/design_evaluation_summary.py`：只读验证图片哈希、数据集指纹、题号、评分绑定与证据，再汇总；不访问模型、数据库、网站或用户账号。

```powershell
python scripts/design_evaluation_summary.py --dataset tests/fixtures/design_evaluation_1k/cases.json --scores docs/design-evaluation-1k-score-template.json --output <新报告.json>
```

结构演练的预期是：十题 fixture 对应预期形状；12 个图片引用哈希可核对；Q07 的 `task_tags` 是故意设置的负样本，真实 `task` 必须显示 missing；人工核验数、生产分类准确率与 DeepFlare 真实检索验收均 null。

## 十题覆盖

| 题号 | 复用原题主题 | 本轮加测重点 |
|---|---|---|
| Q01 | 包装系列 | industry / medium / task；两图不证明项目完整 |
| Q02 | 海报阅读路径 | poster/campaign 合法形状和图像依据 |
| Q03 | 品牌识别 | identity 与无法辨认品牌的未知边界 |
| Q04 | 编辑版式 | editorial 的证据，不能凭网站推定媒介 |
| Q05 | 来源、观察、推断 | 每条来源引文和图像观察可定位 |
| Q06 | 工艺未知 | 不补造材料、成本、印刷工艺 |
| Q07 | 抽象/行业未知 | 空数组可合法；task_tags 不能代替 task |
| Q08 | 同项目多图 | 合成候选 3、获取 2，必须保留 partial，不称完整 |
| Q09 | 同图异项目/旧版本 | SHA 相同不能转移 case/revision、权限、评分 |
| Q10 | 极简包装参考方法 | DeepFlare query→case→原图→来源→相关性证据 |

字段合法形状不是分类语义正确；源项目完整性与“当前选择图片均有回执”分别判定。机器演练不把 synthetic case 当成生产 Project Case Engine 新模型。

## 实际评审怎么填

1. 准备十题的真实已留存证据副本到 private 目录。使用 `mode: retained_evidence`、每题 `synthetic: false`；写入已有 job/asset/revision/SHA/case 身份，不创造新的生产项目。相对图片路径必须留在数据集目录内。
2. 冻结 cases.json 的 SHA256 并写入评分文件 dataset_sha256。替换图像、任务或 revision 后生成新评分文件，禁止沿用旧分。
3. scorecard 沿用 V1.2 `validate_scorecard` 完整格式：question_id/job_id/asset_id/asset_revision/image_sha256/case_id/case_revision/reviewer/reviewed_at/scores/source_evidence/notes。其中 scores 是 classification/evidence/usefulness，0–2 或 null；填写分数必须有证据。
4. 补充 `project_completeness_score` 和 `retrieval_usability_score`，0–2 或 null。填写时必须有已绑定的基础 scorecard，并分别填写 project_evidence / retrieval_evidence。完整性证据注明原 manifest/分页/计数位置；检索证据注明查询、观察时间、case ID、图片哈希及来源关联。不能只写“页面200”。
5. 真人核对图片和来源。2=符合问题且证据可定位；1=部分成立、有明确缺口；0=错误/不能用；null=未测或不足。资料不足不能凭推测给满分。
6. 汇总器只报告“提供了评分的记录”，不会认证评分人或把其转成通过状态。当前生产关系/权限、签名、原图与 DeepFlare 接收仍须各自只读核验。

## 验证与边界

本轮实际运行空模板，所有人工分数未知；不发送任何模型请求。测试覆盖十题、图片哈希、task 字段负例、跨项目/修订不继承评分、补充分数需依据、敏感评语不输出、输出不覆盖输入。人工没有实际评分时不填 0、不把机器预期匹配说成人工通过。

没有数据库变更。回滚删除本包和汇总脚本即可，不改变任何生产素材、任务、模型、授权或自动计划。真实十题人工质量和 DeepFlare 端到端检索仍为待验收。
