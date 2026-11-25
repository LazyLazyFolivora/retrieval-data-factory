# Research Factory · 检索规划数据工厂

输入一个研究范围，由 Agent 自主查询图谱、文献和专业数据库，从实际发现构造多实体问题，并导出问题、参数化检索计划、实际返回、依赖和中文对照。

这是独立项目。当前交付为数据生成系统，不包含选择器训练或完整研报产品。

现支持通用模式及关联发现、多跳连接、多实体比较、证据适用边界四种编排策略；持续生产可选择允许的策略。详见[开发方案](docs/multi-strategy-generation-development.md)和[真实验收记录](docs/multi-strategy-generation-acceptance.md)。目前已产出跨来源样本，但自动批次达标率仍需改善，不能将所有 core 样本视为综合训练题。

新策略的当前目标为有证据支持的多来源综合题，初始策略偏离单独记录；旧样本不自动重新认证。本轮生成优化、实测结果及限制见[多来源优化记录](docs/multisource-generation-optimization.md)，整体边界见[能力说明](docs/current-capabilities-and-boundaries.md)。

## 环境与启动

- Python **3.10**；已在 3.10.8 实测。
- PostgreSQL 14+；本地验收使用 PostgreSQL 18。业务记录和 LangGraph 断点都在 PostgreSQL。
- Node.js **22.12+**，建议 24 LTS。旧 Node 不适用于当前 Vite。
- 一个 OpenAI 兼容模型服务；本次实测为 Qwen3.6-FP8。

Linux：

```bash
python3.10 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp config.example.json config.local.json
cp .env.example .env
```

Windows PowerShell：

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.json config.local.json
Copy-Item .env.example .env
```

编辑 `.env`，填写实际数据库连接：

```dotenv
FACTORY_DATABASE_URL=postgresql://factory:CHANGE_ME@127.0.0.1:5432/research_factory
FACTORY_MODEL_API_KEY=
```

先在 PostgreSQL 创建数据库和用户。该用户需能在指定数据库中创建 schema。也可使用已有数据库：默认仅操作 `retrieval_factory` 和 `retrieval_factory_checkpoints` 两个独立 schema，不改其他项目的表。连接字符串密码中的特殊字符须 URL 编码。

编辑 `config.local.json` 中的 `model.base_url`、`model.model` 和来源路径。无认证模型可保留空的密钥环境变量。配置文件与 `.env` 均已忽略，不应提交。

启动后端：

```bash
# Linux
PYTHONPATH=backend python -m factory serve --host 0.0.0.0 --port 8876
```

```powershell
# Windows；此入口会设置 psycopg 所需的 Selector 事件循环
$env:PYTHONPATH='backend'
.\.venv\Scripts\python.exe -m factory serve --host 127.0.0.1 --port 8876
```

另开终端启动 Vue：

```bash
cd frontend
npm ci
npm run dev -- --host 0.0.0.0 --port 5173
```

打开 `http://服务器地址:5173`。开发代理将 `/api` 转发至 `127.0.0.1:8876`。若后端在其他机器，修改 `frontend/vite.config.ts` 的代理地址。API 文档在 `http://服务器地址:8876/api/docs`。

## 使用流程

如果目标是持续造数据，进入「持续生产」创建生产计划。默认覆盖生物医学全领域：选题 Agent 根据已有范围、领域分布、近期题目和失败记录自动选择下一批范围；多个研究 Agent 并行执行原有综合出题流程，任务结束后自动补充下一项。

默认并行研究数为 2，范围数量上限为 0（持续运行）。可设置小批量范围上限用于验收；也可调整每日 token 预算与单范围预算。暂停会暂停调度及所属任务，恢复沿用记录。日预算按 UTC 日自动更新，包含在途预留与未知模型请求的保守估计；不能把未返回用量当成零。连续空产出或连续选题失败会暂停，恢复不会删除历史或重置当天费用。

页面显示过去 60 分钟产出、已结束范围的成功数、累计用量、单题成本和近期自动选题。导出按钮只选择本生产计划的综合题。实现与验收见 [持续生产](docs/continuous-production.md)。

手动指定范围仍可按以下方式运行：

1. 在「来源与设置」检测模型和来源，确认 PrimeKG、CTD 等文件路径有效。
2. 「新建研究」填写范围、目标题数和预算，选择可用来源。默认「综合研究」；「自由探索」保留普通研究模式。
3. 综合模式先由 Agent 设计 3–4 个互补的信息方面，逐方面真实取证，再根据实际材料构造一个综合问题。详情页显示纲要、方面进度、真实步骤和模型输入，可暂停恢复。
4. 在样本资料库查看问题、中英文回答、检索参数、观察、删步缺失信息，以及综合题的方面—材料对应和跨方面要求。
5. 在「数据集导出」可勾选「仅综合研究题」，直接下载英文/中文 JSONL 或完整 ZIP。默认导出核心样本；辅助和非核心题另选、另文件。

综合模式目标数只统计通过综合检查的核心题；自由模式统计全部核心题。普通核心题仍保留，但不占综合目标。研究可能因预算、不可用来源或证据不足而结束，界面明确显示产出和原因。

综合题要求至少三个互补方面有不同实际材料支撑，并有一个需要组合证据的题意要求。系统核对原文引用及 PMID/PMCID/DOI 别名，避免重复文章冒充多份证据。判定包含模型语义判断，不是数学证明。实现路线见 [综合题改造](docs/integrative-research-plan.md)。

造题角色按预算接收实际观察，只能选择自己收到的证据；材料不足时允许保留较简单的问题，不能强凑方面。证据交接完整不代表语义推导可靠：最新小样本对照没有证明题目质量提升，具体失败归因、成本和限制见 [编排与模型能力诊断](docs/hallucination-diagnosis.md)。

可选的证据依赖图出题实验通过 Web API 的 `composition_mode=evidence_graph` 启用，仅用于综合研究，默认仍为 `direct`。一次出题返回证据节点、依赖、缺口和题目；程序检查不等于语义证明。启用方法及冻结对照结果见 [证据依赖结构实验](docs/evidence-graph-pilot.md)。

另有 `composition_mode=attribution_first` 实验：先选原文编号，再生成带对应出处的题目与答案片段，程序回填引用。选择结果可在同输入的任务恢复中复用。该模式仅核对来源和映射，不保证推导正确，默认不启用。与直接生成、一次修订的真实对照及论文来源见 [先选证据实验](docs/attribution-first-experiment.md)。

## 模型上下文

`context_window=131072` 表示单次输入与输出共享的总窗口。默认工作输入预算 48000、输出预留 8192、安全余量 4096。vLLM 的 `max_num_batched_tokens` 不是单次上下文上限。

系统保留目标、约束、能力目录和近期交互；历史过长时形成带步骤引用的滚动摘要。原始消息和资料仍保留，可按授权步骤回读。每次模型实际收到的上下文单独记录。

LangMem 0.0.30 在 Python 3.10 下存在 `typing.NotRequired` 导入问题，本项目使用小型 `ContextManager` 实现相同的滚动摘要/材料外置模式，没有修改 Python 标准库。

## 来源配置

| 来源 | 配置 | 能力 |
| --- | --- | --- |
| PrimeKG | `sources.primekg.path`；可选 `extra.entity_catalog` | 实体、邻居、实体对关系、共同邻居、有界路径 |
| CTD | `sources.ctd.path` | 化学物/疾病记录，保留直接证据与推断证据 |
| PubMed | 默认公共地址 | 检索元数据、读取摘要、关联文献 |
| Europe PMC | 默认公共地址 | 检索含摘要的记录、读取可获取的 PMC 正文 |
| PubTator | 默认公共地址 | BioC 段落与标注 |
| HGNC / NCBI Gene / Ensembl | 默认公共地址 | 标识查询、实体记录与命名信息 |
| FDA labels / Drugs@FDA | 默认公共地址，可配置 `api_key_env` | 标签与批准记录分开处理 |
| Web | `extra.driver=duckduckgo/searxng/brave`、`base_url` | 网页搜索、公开页面读取与片段定位 |
| DOI 全文 | `path` 为 `fulltext-download` 可执行程序，`extra.pdftotext` 为 PDF 提取器 | 外部下载器获取 XML/PDF，记录来源；不支持扫描 PDF 的 OCR |

PrimeKG/CTD 的 SQLite 是只读外部数据文件，不是本系统业务数据库。示例结构见 [来源清单](docs/source-inventory.md)。WeKnora 按用户要求暂不接入。

Web 搜索需要部署环境能够访问对应提供方；公共 DuckDuckGo 可能无法连接或要求验证码，可改用自己的 SearXNG 或 Brave。全文可用性取决于具体文章、下载器和网络。失败会记录为失败/不可用，不解释为事实不存在。

## 存储与部署

`FACTORY_WORKSPACE` 可指定材料目录，例如 `/data2/retrieval-data-factory`。数据库中的任务索引引用这个共享目录；迁移时暂停任务、完整复制目录并修改配置。不要只迁移 PostgreSQL 而丢失材料。

```text
PostgreSQL
  retrieval_factory              任务、调用账本、步骤、上下文索引、样本、导出
  retrieval_factory_checkpoints  LangGraph 紧凑检查点
workspace/
  evidence/blobs/                SHA-256 去重的不可变材料与消息
  downloads/                     全文下载过程目录
  exports/                       JSONL、manifest、ZIP
```

每步增量记录，不反复保存全部历史快照。原文先落盘再登记引用；崩溃可能留下未引用文件，但不会把半写入文件记为成功结果。恢复保留不确定请求，新尝试使用新编号。备份需同时包括数据库 schema 和整个工作区。

默认 API 内置 Worker 池（`worker_concurrency=3`），关闭网页不影响生成。独立部署可设 `embedded_worker=false`，另开 `PYTHONPATH=backend python -m factory worker`；每个进程启动配置数量的 Worker，使用 PostgreSQL 行锁和租约领取。每个 Worker 串行处理一个任务，生产计划控制研究任务并发。

`model.max_concurrent_requests=2` 控制同一数据库 schema 内、同一模型地址的总请求并发；来源按主机共享请求节流（NCBI 主机间隔 0.4 秒，其他主机 0.1 秒）。其他项目和数据库实例不共享这些配额。模型服务、公共 API 和硬件容量仍决定实际吞吐，Agent 数量不代表线性提速。修改 Worker 池大小需重启服务。

持续生产计划中的系统中断任务在服务恢复后自动续跑，至多自动恢复三次；不确定请求逐次保留并计入保守成本。手动创建的研究保持原来的显式恢复规则。

前端生产构建：`cd frontend && npm ci && npm run build`。将 `frontend/dist` 部署到 Nginx，SPA 路由回退至 `index.html`，反向代理 `/api/` 至后端。示例在 [deploy/nginx.conf](deploy/nginx.conf)。工作台本身未实现账号认证，应放在受控内网或已有认证代理之后。

## 数据格式与边界

ZIP 包含 `dataset.jsonl`、`dataset.zh.jsonl`、`manifest.json`；可附带完整证据。每行包含问题、公开上下文、参考计划、实际步骤、参数模板/实际值、观察、必要性检查、成本线索和来源目录。无需打开 `trace_url` 才能取得训练数据。

`learning_views` 提供问题到计划、状态到动作两种视图。为避免每一步重复嵌入全部历史，逐步输入使用样本内引用：

```python
import json
from factory.exporter import materialize_input

sample = json.loads(open('dataset.jsonl', encoding='utf-8').readline())
transition = sample['learning_views']['state_to_action'][0]
model_input = materialize_input(sample, transition)
target = transition['target']
```

此输入不含参考答案、私有出题上下文或未来观察。参数引用采用 `{"from_step":"r1","path":["records",0,"id"]}`，不是字符串表达式。未公开的 PMID/DOI/URL 必须先检索取得。参考轨迹可从已录制的相同请求复用返回，复用与原始请求均留痕。

综合造题角色只选择实际发现的证据步骤。`evidence_plan.py` 复用取得这些材料的真实查询，补齐依赖，并将已观测到的文献编号绑定至先前返回中的实际位置。它不会重新编造查询或默认读取第一个结果；编译后仍接受公开参数检查和回放。

删步检查基于模型给出的语义支持集合与程序核对的执行依赖，是有依据的参考轨迹，不是全局最优或形式证明。答案只做一次轻量检查和至多一次局部文字修订。答案质量与规划训练资格分开。

精确公开题去重；同一证据记录集合采用保守分组，按组稳定划分 80/10/10。中英文共享组和划分。分组不是完备的语义同题识别；正式研究前还需按实际实验要求审查跨组重叠。

## 验证

```bash
python -m pytest -q --basetemp=workspace/pytest-local
python -m ruff check backend tests
cd frontend
npm run build
npx playwright install chromium
npm test
```

Python 测试需配置 PostgreSQL，自动使用随机 `rdf_test_*` schema，结束后删除自己的 schema，不写业务表。测试夹具只在 `tests/` 中，不作为真实题目或验收数据。

浏览器测试启动本项目独立的 5198 端口，已占用时会直接报错，避免误测其他项目。可用 `BROWSER_EXECUTABLE` 指定现有 Chromium 可执行文件；这些 UI 回归测试拦截 API，不消耗真实模型。初始 API 验收见 [原始验收记录](docs/acceptance.md)，综合题质量、全部尝试和训练边界见 [综合题验收](docs/integrative-acceptance.md)。

完整技术路线见 [实现文档](docs/implementation.md)、[Agent 架构](docs/agent-architecture.md) 和 [需求文档](docs/requirements.md)。
