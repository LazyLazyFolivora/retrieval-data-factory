# 实现文档

版本 1.0 · 2026-11-25。描述当前源码，替代开发前技术草案。部署见 [README](../README.md)，完整约定见 [需求文档](requirements.md)。

## 实际技术栈

Python 3.10、FastAPI、Pydantic 2、HTTPX、LangGraph、psycopg 3/pool、PostgreSQL；Vue 3、TypeScript、Vite、Pinia、Vue Router。依赖固定于 requirements.txt 和 package-lock.json。

业务状态与检查点使用 PostgreSQL 独立 schema。PrimeKG/CTD SQLite 只读。WeKnora 按用户最新要求暂不接入。

LangMem 0.0.30 在实际 Python 3.10 下导入失败，ContextManager 自行实现滚动摘要/材料外置，不修改标准库。Qwen 网关合并 system 消息，以匹配服务模板。

## 工作流与职责

研究范围 → Agent 研究 → 真实查询 → 从发现构造问题 → 公开参数参考回放 → 支持矩阵与删步 → 一次轻量答案检查 → 中英文样本 → JSONL/ZIP。

研究 Agent 根据实际返回提出局部计划，已能确定的步骤连续执行，只有新的信息需求才重新决策。没有固定图谱→PubMed路线。可选独立研究分支，每次运行最多两个、每分支最多三轮决策，共用总预算，无递归委派。分支计划与动作下标可恢复。

| 文件 | 职责 |
| --- | --- |
| contracts.py | 任务、动作、结果引用、问题、支持矩阵、翻译契约 |
| settings.py / app.py | 配置、预算校验、任务控制、来源检测、样本、导出 API |
| worker.py | 行锁领取、租约、取消、过期恢复、独立进程配置刷新 |
| engine.py | LangGraph 阶段、自主研究、造题、回放、样本和分支游标 |
| model.py | OpenAI 兼容调用、token 预算、一次格式修复、真实消息记录 |
| context.py | 有引用记忆、近期消息、上下文装配与压缩 |
| sources/registry.py | 能力目录、来源绑定、参数解析、可见观察、请求复用 |
| sources/graph.py | 只读图谱、统一分页、有界路径、CTD 索引 |
| sources/external.py / base.py | 真实外部适配器、有界 HTTP、公开 URL 检查、脱敏 |
| validation.py | DAG、公开定位符检查、支持集合、必要性和删步 |
| store.py | PostgreSQL 短事务和内容寻址材料 |
| exporter.py | 流式 JSONL、双语分组、样本内输入引用、完整材料打包 |
| prompts/*.md | 实际角色提示词，版本摘要保存在样本中 |
| frontend/src/views | 创建任务、研究过程、样本审阅、导出、来源配置 |

文件相对 backend/factory（frontend 项除外）。阶段为 research、execute、compose、replay、audit、review、translate、next。LangGraph 状态仅有 run_id；业务库持有当前阶段、候选编号、计划引用、动作下标和分支游标。

## 动作树和参数

- graph：resolve、neighbors、relations、common_neighbors、paths。
- external：documents.search/read/locate、records.search/lookup、references.expand。
- knowledge_base：当前不注册来源。
- context.read/search：运行辅助，不视为额外外部科学证据。

capability_id 表示检索方法；semantic_args 是对象和限定条件；information_need 是简短信息需求；source_id 是实际来源绑定。能力目录公开真实参数、限制、版本和图谱实际关系枚举。

结果引用为 JSON 对象：`{"from_step":"r1","path":["records",0,"id"]}`。不是 `${...}` 字符串，不执行表达式。条件先于分支参数解析，空结果时不会先访问 records[0]。未公开的 PMID/DOI/URL/图谱内部标识必须先检索取得。程序核对显式定位符；语义检查负责隐含答案、限制条件和任务信息义务。

## 造题和验证

造题选择实际发现交集中的有界问题，通常包含 2–4 个信息要求。未检索到的流行率、疗效或因果信息不应变成题目义务。计划结构错误至多一次局部修复，JSON 契约错误至多一次格式修复。

默认 `research_mode=integrative`：研究纲要包含 3–4 个互补方面，编排器逐方面推进真实调查。`evidence_packet.py` 按预算均衡传递各方面引用的完整观察，记录省略与不可用项，不传研究角色的自由文字结论；造题角色输出 `SynthesisQuestion`，仅能选择本次输入实际可见的证据步骤。若提出三个以上方面却选取不足三份材料，允许在本次造题内局部调整一次；诚实的 1–2 方面候选不强行补足第三方面。`evidence_plan.py` 复用真实查询和参数引用闭包，生成 `QuestionDraft`。参考计划不再由造题角色凭记忆重写。自由模式 `open` 保留原有计划生成流程。此交接修复未证明总体题目质量改善，诊断见 [编排与模型能力](hallucination-diagnosis.md)。

实验参数 `composition_mode=evidence_graph` 使用 `EvidenceComposition`（图及原有 draft）代替直接输出题目；普通模式保持默认。`evidence_graph.py` 检查引用、无环依赖、缺口隔离及要求与材料对应，报告明确标记 `semantic_status=not_checked`。图保存在 `composition.evidence_graph` 产物及事件中，事件的 `content_ref` 可通过材料接口读取；不加入公开解题输入或训练目标。缩包时与 Gateway 共用 `contract_messages`，将输出 schema 一并计入输入预算。实验不增加固定的模型调用，细节见 [试验协议与结果](evidence-graph-pilot.md)。

`composition_mode=attribution_first` 由 `attribution.py` 实现两个生成调用：`EvidenceSelection` 只选真实片段 ID；`AttributedQuestion` 输出信息要求和带出处的答案片段。两次请求分别计入完整 schema 和消息预算，截减只删完整片段/记录并记录省略数。编译器验证局部映射和全局覆盖，再生成原有 `SynthesisQuestion`；语义仍由既有流程处理，不追加审核 Agent。成功的选择按候选 session、实际输入、模型配置指纹保存，显式恢复同输入时复用选择，不重复付费。修改证据/范围/配置会使选择失效。原始选择、失败响应、成功归属均为私有产物；成功事件带材料引用，默认导出不暴露这些私有构造记录。详见 [先选证据实验](attribution-first-experiment.md)。

下一候选的纲要设计使用新的有界上下文，明确传入上次实际方面覆盖、联合支持、缺失信息或最新拒绝原因。不会只提供“综合性不足”这一笼统标签；编译失败也会替换陈旧反馈。

现有轨迹审核同时提供方面关联、跨方面支持集合和短原文引用。`synthesis.py` 核对实际内容、论文别名、方面与不同材料的匹配和联合支持。至少三方面、三个不同材料、一个跨方面综合要求通过后，`validation.integration.eligible=true`。普通核心题仍保存，但不计入综合目标。前端可筛选综合题；导出请求 `integrative_only=true` 可只导出此子集。

审核输入含程序从实际材料提取的 `citation_options`。模型优先返回 `step_id + quote_id`，程序验证归属后填入原文和 record_id，避免模型改写引文。无效编号不会退回偶然匹配的自写引文；原始模型响应仍保留。路径和共同邻居按实际见证边识别材料，与邻居查询的同一条边去重。

公开回放隔离于私有构造上下文。相同来源、版本、参数的请求可复用录制结果，并保存 reused_from 与原始请求；新参数必须执行。回放没有伪造一个当场作出决策的 Agent。

一次语义审核给每项要求列出实际支持集合。程序核对执行与引用、删去冗余步骤，再检查删减后的计划。仅实际参数、条件、材料生产关系能构成执行必要性，纯 depends_on 声明不能制造必要步骤。删掉某观察时保留其他观察，另报执行阻断。可实际验证一个备选计划，不枚举全部可能路线。

核心样本需任务清楚、信息足够、参数公开、执行通过，至少两个有效检索动作必要。evidence_compositional 另标是否存在至少两个证据贡献。搜索取得编号→读摘要可以是必要的两步，不因此声称两份独立科学证据。

参考答案仅做一次轻量一致性检查，可局部修订一次；答案质量与规划资格分开。合法但信息不足为辅助样本；任务不清楚、参数泄漏、无效支持矩阵、执行故障为诊断，不冒充证据不足训练例。

同一次轻量检查的 `question_supported=false` 表示题目本身需要未取得的信息，或把另一种干预/人群/结局当成所问对象；这种范围错配取消核心与综合资格，进入辅助集并向下一候选提供具体原因。只涉及答案措辞的修订不触发这一规则。没有新增审稿轮次。

semantic_checked 不是形式证明；deletion_minimal 仅相对于本次观察、支持矩阵和参数模板，不是全局最优。

## 上下文与存储

实际发送消息、计数方式、输出预留和真实使用量均留痕。输入过长时，对较早消息做含步骤引用的事实/约束/未知/失败/假设摘要，保留近期四条完整消息。摘要不是新证据，原消息与材料仍可回读。可见片段和完整原文分开，不能把缓存全文当作已经全部看过。

摘要最多保留 12 条有引用事实、8 项目标约束、8 项待查项、8 项失败查询和 5 项假设；每条事实最多 500 字符。输出预留 3500 tokens，提示目标低于 2500，避免真实长任务中摘要自身不断膨胀而被截断。

PostgreSQL 表：runs、events、calls、messages、contexts、steps、artifacts、samples、exports。行锁 SKIP LOCKED 领取，随机 lease owner 每次唯一，状态写入验证 owner 和期限。终态调用不可覆盖；取消/失联标记 indeterminate，新尝试保留新编号。轮询层数据库短暂失联会重连。

Blob 按 SHA-256 去重，临时写入/fsync/替换后用短事务登记引用。阶段游标和检查点不含完整历史。全文材料可按引用打包；原始请求、返回 URL、异常中的凭证脱敏。多个 worker 需要共享数据库和材料工作区。

目前未启用自动材料过期删除，不应删除仍被任务/样本引用的 blob。迁移和备份必须同时包含数据库与工作区。

## 导出

JSONL 自含问题、公开上下文、参考计划、实际参数、观察、要求、验证、备选路线、来源目录。learning_views 用样本内字段/步骤引用重建逐步输入，避免每一步复制全部历史。materialize_input 只允许公开字段和此前观察；答案、私有构造记录、未来观察不进入规划输入。

中英文共享 sample_id、task_group_id、轨迹和 split。双语成对导出时未完成翻译的记录计入排除统计。核心默认导出，辅助/简单题独立文件；原材料可选，包含主轨迹与备选轨迹引用。

精确公开题去重；记录 ID 集合或来源观察摘要用于保守分组，按组稳定划分 80/10/10。这不是完备语义同题聚类，正式实验仍需按实验要求检查跨组重叠。

监督标记为 verified_reference，不能声称这些都是公开解题 Agent 实际作出的决策。构造阶段实际调用单独保留。

## 运行边界

Web 显示状态、阶段、产出、调用量、token、有效运行时间、真实上下文、轨迹与来源错误。物理请求计数覆盖已记账的模型生成和来源 HTTP；tokenizer、健康检查、外部下载器内部请求不声称完整计量，未知费用不记为已知零成本。

公共来源可能连接失败、限流、验证码或全文受限；一次探测成功不代表永久可用。有界路径/空搜索不证明事实不存在。UI 未实现账号系统，应部署在受控网络或已有认证代理后。

自动 fixture 只验证软件，不计作真实题目。真实验收通过 Web API，使用实际 Qwen/数据源，分别报告核心、辅助、失败与未达目标情况。
