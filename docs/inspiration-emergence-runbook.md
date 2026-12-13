# 灵感涌现 0.1.0 · 运行与验收

桌面入口为「素材库 → 灵感涌现 → 设计假设」。在「整理做法」仍能查到原索引，「五图小样」仍是带标注的规则演示。运行人员可在「运行控制 → 涌现任务」区分未运行、阻塞、失败、过期和成功零产出。

点击「待验证灵感」可单独查看有观察依据、有新增选择和检验方法的假设。展开「查看边界与依据 → 对照原整理卡」可核对模型概括与来源原文。在「记录应用反馈」中登记实际任务、执行情况和观察结果。后台复核后，用同一方法 ID 读取新版本。该入口下另附项目讨论的四册书示例。

## 持续追问

在「素材库 → 灵感涌现 → 设计假设 → 持续追问」查看正式库中的问题。可按问题或所缺线索搜索。每条列出产生它的作品和可见观察、希望再看到的证据、最近一次比较及可能的新做法。操作员在「运行控制 → 涌现任务 → 持续追问」查看最近 30 条记录中仍有权查看的内容，包含影子任务和任务编号。打开页面、搜索、翻页都不创建模型请求。

1. **提问。** 审核后的整理事件触发正常推理，同次可留下一个问题。即使没有新方法也能保留问题。需要有有效的观察编号、具体问题和所缺的视觉证据。没有合适的问题允许留空。模型提问和方法版本分别保存。
2. **等待。** 每个问题从发起任务时看到的最新整理事件编号起向后检查。原任务生成期间到达的素材以及已由其他任务合并处理的事件仍可检查。每次最多推进 24 个问题，每个问题最多检查 48 条事件，下一轮从上次位置继续。优先处理进度最靠前的积压记录。多次轮询同一批输入不会重复发请求。
3. **重访。** 新记录要有可展示、可分析的有效专项观察，图像哈希和作品来源组都要独立。所缺线索与新观察按已有检索别名和词项匹配，去掉常见泛词和完全相同的旧观察。标题命中不触发。词项只用于选择比较对象，是否补足证据由模型判断。只要模型授权、日额度和资源允许，下一次后台处理就可以比较。配置 `MATERIALS` 至少为 2 才能装入新旧两件作品。
4. **回答。** 重访仅允许提出一条待验证的新选择或明确返回零条，需要同时引用原问题的那条观察和新图观察。重复做法被过滤，仍无答案时原问题继续等待。重访不创建下一代问题。新候选只计入待验证，不代表已证实。撤回原来源时问题隐藏，撤回回答所需的新来源时隐藏回答，后台处理失效事件后原问题可继续等待。

重启沿用 SQLite 中的 `em_questions`、`em_wakes` 和现有事件、任务及回执表。诊断时先看是否有可用整理卡，再查任务的 `review` 或 `revisit` 触发类型。等待中、额度阻塞、调用失败、比较后证据仍不足分别处理。不会定时重问同一对作品。开发、日常、低频三档及旧作巡检仍为[离线试验](inspiration-emergence-rhythm.md)。

## 输入与部署

一个工作台数据库构成一个内部知识库。生产适配器从 `inspiration_decisions` 读取已审核、允许展示和分析、能回指专项读图任务的整理条目。在同一 SQLite 事务记录新增和失效事件。历史人工条目没有真实观察绑定时保留在整理索引。项目是否齐全不影响准入。

使用现有工作台启动方式，后台执行需要 `OMNISIGNAL_WORKBENCH_WORKER=true`。表和既有整理条目的事件在打开工作台时建立。生成默认关闭，默认预算为零。查询、浏览与打开详情均不调用模型。下表中的变量均带 `OMNISIGNAL_EMERGENCE_` 前缀。

| 设置 | 默认值 | 作用 |
|---|---|---|
| MODE | off | off 停止生成，shadow 使用独立的试验任务与方法，live 写正式库。切换到 live 后按真实输入重新处理，影子结果不会因开关变化而上线。 |
| TEXT_AUTHORIZED | false | 确认当前服务端端点及 Qwen 型号获准接收本库的结构化文字后设置为 true。只使用单图 Nova 协议的部署保持阻塞。 |
| MODEL、BASE_URL、API_KEY | 沿用工作台直接模型配置 | 可以单独配置文字推理端点。必须使用受信 HTTPS，密钥只存在服务端。 |
| DAILY_REQUESTS | 0 | 涌现独立使用 UTC 日请求额度。在发请求前预留，超时也保留登记。 |
| MAX_TOKENS | shadow 16000，live 4500 | 单次文字输出上限。留空按模式选择，显式值优先。 |
| READ_TIMEOUT_SECONDS | shadow 1800，live 90 | 文字推理读取超时，单位为秒。连接超时仍为 10 秒。 |
| CONCURRENCY、INTERVAL_SECONDS | 1、30 | 并发可设为 1 至 4。调度在工作台独占 worker 锁下运行，遵守现有分析暂停和资源准入。 |
| MATERIALS、EXPLORE_SLOTS | 6、1 | 每轮最多 16 条整理材料。探索名额用于尝试不同媒介，来源分组随输入冻结。 |
| DESKTOP_READ、AGENT_READ | false、false | 独立开放桌面或服务身份读取。关闭生成不影响本来可读的正式版本，关闭读取不改变已授权反馈的处理。 |
| CLIENTS_FILE | 无 | 服务凭据清单在容器内的只读文件路径。内容仅含身份 ID、凭据 SHA-256、接收对象和权限。 |
| FEEDBACK_PER_HOUR | 60 | 每个写入身份一小时内的采用反馈超过该量时隔离，未经核查不参加推理。 |

先在影子模式用已授权的小批量输入检查回执、用量、增量与弃答，再决定是否开放正式读取。不同模式使用同一部署的日额度。每次部署调整通过工作台重启加载。Compose 入口为 `deploy/compose.workbench.yaml`，服务凭据文件可挂到自选只读路径。不要把密钥或用户素材写入 Git。

12 月 11 日的交接页记录了工作台直接模型的型号 `qwen/qwen3-vl-30b-a3b-instruct` 和 Base URL `https://fal.run/openrouter/router/openai/v1`。影子 Worker 可以从工作台继承这两项和已配置的服务端凭据，并自动拼接 `/chat/completions`。交接样例的付费读图额度为零。涌现试验单独使用 `OMNISIGNAL_EMERGENCE_DAILY_REQUESTS`，在获准将该批结构化文字送入此端点后开启 `OMNISIGNAL_EMERGENCE_TEXT_AUTHORIZED`。

## 一件作品的接入检查

1. 使用操作员会话先核对 `/workbench/api/summary`。同一会话访问 `/workbench/api/inspiration-methods`、`/workbench/api/emergence/runs` 和 `/workbench/api/emergence/methods?validation=hypothesis`。本版即使关闭生成和读取也会注册这些路由。若概览正常而三处均为 404，先核对线上镜像、前端构建和网关转发。
2. 打开「运行控制 → 涌现任务 → 接入检查」。检查项显示后台执行、专项读图、是否已有合格整理卡、文字端点配置与授权、UTC 日额度、桌面读取。此页不发模型请求，配置通过只说明满足本地配置条件。端点能否处理请求以实际回执为准。
3. 复核当前分析与展示许可、图片哈希，另存原整理卡。使用直接模型时开启 `OMNISIGNAL_WORKBENCH_DESIGN_SKILLS=on` 并核对专项剩余额度。额度耗尽时可能回落到普通分析。确认本次任务确有专项详情、审核通过且卡片有观察编号。已人工整理的作品不会自动覆盖。采用建议后逐项核对再保存，改写原文或将观察改成推断会解除专项证据绑定。
4. 获准后用独立影子环境、单件作品和一次文字请求验证。核对整理版本、涌现任务 ID、请求回执、引用与结果。正式读取仅限正式库，需按现时许可重新生成。影子模式隔离涌现结果，不会隔离上游素材编辑和审核。

## 为什么限制输出

[设计记录](inspiration-emergence-design.md#L194)要求控制单次任务、并发及每日调用成本。具体数值是可调整的工程配置。尚未找到把 4,500 选为最佳值的测算。工作台有几种不同的限制。

| 范围 | 限制与核对方法 |
|---|---|
| 文字输入 | 入队后检查冻结的材料 JSON。UTF-8 在影子模式超过 512,000 字节、正式模式超过 128,000 字节会阻塞，原因是 `input_size_limit`。这项检查不含系统提示词，不能推算成固定 token 数。 |
| 文字输出 | 开发使用 shadow 模式，默认 16,000。正式模式默认 4,500。请求发送的是上限，实际用量见回执。达到上限而截断记为失败。2,100 是本机对照实验的设置。 |
| 单图分析 | 直接模型普通读图请求上限 6,000，专项读图请求上限 10,000。每日请求次数和专项配额另计。 |
| 上下文 | 12 月 11 日和 13 日本机试验使用 8,192 tokens 的上下文，输入和生成共用。放宽请求上限不会扩大上下文。如果托管端点按输入量加最大输出量检查容量，需将显式上限设在该端点的剩余容量内。 |

12 月 13 日起先放宽开发试跑的空间。稳定后再决定是否收紧。运行控制按模式、协议和实际模型分组，展示最近 30 条任务中已完成且返回输出用量的样本数、平均值和 P95（向上取整到第 95 百分位的样本），截断次数单列。测试替身、缺失用量及失败请求不进入均值。短窗口仅供排查，定值前应覆盖不同规模的材料及反馈复核。

首次整理触发且无已有方法和反馈时使用 `emergence-discovery-2`。候选最多一条，引用一条可见观察，摘录同卡已有做法，说明新任务下的操作和能区分成败的试法。无发现时保留理由。服务端绑定来源与版本，补入待验证状态。已有方法比较、反馈和重评使用 `emergence-text-3`，问题重访使用 `emergence-revisit-1`。核对中断请求时，`reply.batch` 填相应协议的原始对象，禁止把补全后的卡片当成首次发现回执。

桌面会话只读接口为 `GET /workbench/api/emergence/questions?q=&offset=0&limit=10`，沿用 `DESKTOP_READ` 开关并仅返回正式库内容。服务账号接口不提供问题或影子记录。

## 读取和反馈

工作台 API 前缀为 `/workbench/api/emergence`，使用登录会话。查看允许 viewer，写反馈需要 operator 或 admin 和 CSRF。服务前缀为 `/knowledge/emergence/v1`，使用 Bearer 凭据，两个前缀共用一套版本读取和授权逻辑。

| 请求 | 返回 |
|---|---|
| GET /methods | 接受 q、medium、constraint、validation、offset 和 limit。按相关性返回当前可见版本、具体选择、匹配理由和 has_more。无匹配时 items 为空。 |
| GET /methods/{id} | 可传 version。显示设计判断、固定与可变项、边界、原观察和实际应用依据。不可读时统一返回 404。 |
| POST /feedback | 接收方法 ID 与版本、应用 ID 和客户端事件 ID。只接收结构化摘要。返回 accepted 和 duplicate，相同身份的同一次事件可安全重送。 |
| GET /runs | 仅工作台运行人员可读。含排队与完成情况、零产出、请求回执、用量、合并事件、隔离数和已处理反馈的平均时延。 |

服务清单采用以下结构。为读客户端和反馈客户端签发不同的高熵凭据，在清单中分别赋予 `read` 或 `feedback`。示例占位符不能用于登录。

```json
[{
  "id": "drawing-reader",
  "sha256": "<服务凭据的 SHA-256>",
  "permissions": ["read"],
  "recipient": {"kind":"library","origin":"https://example.invalid","library_id":"design"}
}]
```

接收对象必须与当前工作台出版策略完全匹配。产生该版本时看过的所有材料，包括相近方法的上游依赖，均须有当前接收对象的有效授权记录。模型没有引用的上下文也可能影响推断，因此权限检查覆盖整份输入。桌面反馈默认仅供内部复核，依赖它产生的版本也仅供内部使用。Agent 转述的人评会保留渠道标签。来源撤回后，后续搜索、旧版、直达详情与桌面来源跳转会重新检查。已打开的桌面页在重新获取结果时更新，可见页面默认每 15 秒复查。服务端无法收回接收方在获准期间已保存的内容。

反馈示例仅演示契约。客户端在第一次提交前生成并保留事件 ID，重试同一提交时复用它。多方针对同一应用的意见共用 application_id 和原方法版本，修正意见用 corrects 指向本身份的原事件。服务端绑定身份、渠道和时间。已选择但未执行时使用 not_applied 和 unknown，仅浏览时 adopted 为 false 且 execution、outcome 都为 unknown。

```json
{
  "method_id": "<读取返回的 ID>", "method_version": 1,
  "application_id": "example-banner", "event_id": "example-banner-feedback-1",
  "adopted": true, "execution": "applied", "outcome": "limited",
  "assessed_by": "designer", "task_context": "海报改横幅",
  "basis": "裁切后标题与主图的接触点消失"
}
```

## 出错与恢复

- 缺能力、额度不足或分析暂停时保留任务。配置恢复后重新检查来源和预算。结构错误或假引用使整批失败，不写部分候选。
- 输入或方法库在调用期间变化会阻止提交。调度器会用当前输入重新组批。新增方法的版本不会触发自身。
- 已保存结构化响应的任务可以继续提交。超时、未知执行结果和没有响应的在途任务进入等待核对，后台不会擅自重发。
- 运维核对使用下列命令。设置 `PYTHONPATH=src` 后在仓库根目录执行。`DATA` 为已有工作台目录。repair-events 只补漏记的上游版本。旧运行、请求和额度记录保留。明确重试最多两次，重试也须重新准入。

```sh
python -m omnisignal.workbench.emergence.recovery DATA repair-events
python -m omnisignal.workbench.emergence.recovery DATA evaluate COMPLETED_JOB --note '用当前来源再评测一次'
python -m omnisignal.workbench.emergence.recovery DATA reconcile JOB REQUEST completed --reply reply.json --note '已与供应商核对'
python -m omnisignal.workbench.emergence.recovery DATA reconcile JOB REQUEST confirmed_not_executed --note '供应商已确认未执行'
python -m omnisignal.workbench.emergence.recovery DATA reconcile JOB REQUEST retry_failed --note '已定位并修正失败原因'
python -m omnisignal.workbench.emergence.recovery DATA release-feedback FEEDBACK_NUMBER --note '已核查反馈来源'
```

evaluate 会建立关联原任务的独立评测，仍须获得新额度并核对当前权限。可针对一次暂停建议重新评估，保留原方法 ID 和版本历史。

completed 使用供应商核对得到的 JSON，包括 request（本地请求 ID）、model、provider_id、usage（不可得时为 null）和 batch（原候选响应）。复核后的回执仍执行引用、版本和权限检查。不要把内部推理过程、客户原稿或凭据放入回执。

## 质量验收

验收时区分契约测试和真实应用。真实评测使用与五图小样无关且有用途依据的作品，开发与留出样本按作品分组。先在隔离评测库运行真实影子任务，再为每条任务登记陌生 brief 和独立开发作品 ID。

```json
{"development":["<开发集素材 ID>"],"cases":[{"job":"<留出影子任务 ID>","brief":"横幅需要更换主图，同时保留系列识别。"}]}
```

`PYTHONPATH=src python scripts/evaluate_emergence.py DATA/workbench.sqlite3 plan.json PRIVATE_OUTPUT` 以只读方式核验权限、哈希、同源组和回执。输出目录须为新目录。内部设计师读取 `review.json`。评测负责人单独保管 `key.json` 中的组别，以及 `ledger.json` 中的来源、授权、冻结版本、用量及失败记录。

给 Sol 等作图 Agent 试作时，在同一份 plan 顶层填写实际接收库的 `recipient`，并在命令末尾加上 `--agent-config 当前工作台自动整理配置.json`。工具按配置中的发布授权核对每份依赖的素材版本、已有方法和反馈受众，再为每组生成一个独立的 `agent-<随机编号>.json`。给同一接收库的两个独立会话各交付一份，按变体编号收回作品。导出不会创建授权。私有副本按来源的撤回要求管理。

同一 brief、Agent 和约束下，分别试作两组方案，保留成图与应用编号。评审分别记录是否新增可执行选择、是否只是换词、哪条观察支持哪个判断，以及选择、执行、可判断结果和副作用。开发者、Agent 自评与独立设计师意见分开报告。增量比例使用已独立评审候选作分母，效果比例仅使用已执行且有结果的独立应用，分母为零时不计算。单次试作不证明普遍有效。首版不提供 MCP 服务。
