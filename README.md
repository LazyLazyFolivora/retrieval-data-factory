# Research Factory · 检索规划数据工厂

本项目用研究 Agent 检索图谱、文献和专业数据库，从真实返回中构造研究问题与参考检索轨迹，导出供检索规划模型训练的数据。当前交付包括 FastAPI 后端、PostgreSQL 存储、Vue 工作台、主题导入和训练集导出。它不包含选择器训练服务或完整研报产品。

**最短使用路径：**配置 PostgreSQL 和模型 → 启动后端与前端 → 在「批量出题」填写目标题数并导入主题文件 → 查看进度 → 下载训练集。

## 1. 环境要求

| 组件 | 要求 |
| --- | --- |
| Python | 3.10；依赖锁定在 [requirements.txt](requirements.txt)，项目在 3.10.8 验证过 |
| PostgreSQL | 14+；保存业务记录、任务状态和检查点 |
| Node.js | 22.12+；用于构建 Vue 前端，`nvm` 不是必需的 |
| 模型服务 | 可从后端访问的 OpenAI 兼容 Chat Completions API |
| 磁盘 | 工作区用于证据材料和导出文件；建议放在有充足空间的数据盘 |

下文命令均在**项目根目录**执行，除非特别说明。服务器只部署 Linux 时按第 2～5 节操作；本地 Windows 开发命令见文末。

## 2. 准备 PostgreSQL

在 PostgreSQL 主机上创建数据库和登录用户。已有可用数据库时可跳过创建步骤：

```bash
sudo -u postgres psql -c "CREATE ROLE factory LOGIN PASSWORD 'replace_with_a_password';"
sudo -u postgres psql -c "CREATE DATABASE research_factory OWNER factory;"
```

数据库用户需要能在该数据库内创建 schema。服务启动时会自动创建 `retrieval_factory` 和 `retrieval_factory_checkpoints` schema 及所需表，**无需另跑迁移脚本**。如果使用已有数据库，可在 `config.local.json` 中修改 `database.schema_name`，以免与其他实例共用表。

## 3. 安装和配置后端

```bash
python3.10 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp config.example.json config.local.json
cp .env.example .env
```

编辑项目根目录的 `.env`。以下为本机 PostgreSQL 的示例，密码请替换：

```dotenv
FACTORY_DATABASE_URL=postgresql://factory:replace_with_a_password@127.0.0.1:5432/research_factory
FACTORY_MODEL_API_KEY=
FACTORY_WORKSPACE=/data2/retrieval-data-factory
```

- `FACTORY_WORKSPACE` 是证据与导出文件的**实际写入目录**；省略时使用项目内的 `workspace/`。运行服务的 Linux 用户必须能创建并写入该目录。
- 数据库密码若含 `@`、`#`、`/` 等连接串特殊字符，先做 URL 编码。
- 模型无需认证时，`FACTORY_MODEL_API_KEY` 可以留空。若服务需要密钥，在此填写；不要把真实密钥写进 `config.local.json` 或提交到 Git。
- `.env` 和 `config.local.json` 已被 Git 忽略。

编辑 `config.local.json`，至少核对这两项：

```json
{
  "model": {
    "base_url": "http://127.0.0.1:8000/v1",
    "model": "Qwen3.6-FP8"
  }
}
```

上面只展示需要核对的字段；**不要用这段最小 JSON 覆盖示例文件**。保留示例中的其余配置，确保 `model.model` 与模型服务实际公布的名称一致，`base_url` 是从**后端所在机器**可访问的地址。示例默认单次总上下文 131072，工作输入预算 48000、输出预留 8192、安全余量 4096；若模型服务实际配置不同，需一起调整。

### 检索来源

`config.example.json` 已列出 PubMed、Europe PMC、PubTator、HGNC、NCBI Gene、Ensembl、FDA 与 Web 等来源。PrimeKG 和 CTD 使用本地只读 SQLite 文件；若已准备副本，把 `sources.primekg.path`、`sources.ctd.path` 改为真实绝对路径。没有副本时可将相应来源的 `enabled` 改为 `false`，不要保留示例的 `/data/...` 路径并误以为已经接通。

网页搜索可用 Tavily。在 `.env` 中设置 `TAVILY_API_KEY`，或用逗号分隔的 `TAVILY_API_KEYS` 配置多个 key；在 `config.local.json` 的 `sources.web` 中设置：

```json
{
  "enabled": true,
  "base_url": "https://api.tavily.com/search",
  "api_key_env": "TAVILY_API_KEY",
  "extra": { "driver": "tavily" }
}
```

这段也是 `sources.web` 的局部示例，不要覆盖整个配置文件。多 key 会在限流、失效或额度不足时切换；若它们属于同一账户，不能增加账户总额度。部分来源需要代理时，可在 `.env` 设置 `FACTORY_SOURCE_PROXY=http://127.0.0.1:7890` 和 `FACTORY_SOURCE_PROXY_SOURCES=hgnc,ensembl,europe_pmc`。来源配置详情见 [来源清单](docs/source-inventory.md)。

## 4. 启动与检查

开发或首次验收时，直接启动带内置 Worker 的后端：

```bash
PYTHONPATH=backend .venv/bin/python -m factory serve --host 127.0.0.1 --port 8876
```

另开终端运行前端开发服务器：

```bash
cd frontend
npm ci
npm run dev -- --host 0.0.0.0 --port 5173
```

打开 `http://服务器地址:5173`。Vite 默认把 `/api` 代理到同一台机器的 `127.0.0.1:8876`；若后端在别处，在 `frontend/.env.local` 设置 `FACTORY_API_TARGET=http://后端地址:8876` 再重启 Vite。开发时可通过 `http://服务器地址:5173/api/docs` 查看 API 文档；生产环境使用 Nginx 域名下的 `/api/docs`。

启动后先检查：

```bash
curl http://127.0.0.1:8876/api/health
curl http://127.0.0.1:8876/api/model/health
```

`/api/health` 的 `status` 应为 `ok`，并会显示当前 `workspace` 路径。在工作台「来源与设置」查看哪些来源已配置，并对需要的来源运行可用性检查。只有已配置、已启用的来源会默认参与新批次。

## 5. 生产部署：systemd + Nginx

在正式服务器上先按第 2、3 节完成数据库、虚拟环境、`.env`、`config.local.json` 和工作区。以下示例假设代码位于 `/srv/retrieval-data-factory`；所有路径和 `User` 都要替换为实际值。`User` 是 Linux 运行用户，与第 2 节的 PostgreSQL 角色是两回事。确认数据盘已经挂载，并让运行用户能读代码、写 `FACTORY_WORKSPACE`；Nginx 用户还需能读取 `frontend/dist`。

例如将工作区放在 `/data2` 时，先创建目录（替换用户名；已有数据时先确认目录内容和所有权）：

```bash
sudo install -d -o YOUR_LINUX_USER -m 750 /data2/retrieval-data-factory
```

构建前端：

```bash
cd /srv/retrieval-data-factory/frontend
npm ci
npm run build
```

创建 `/etc/systemd/system/retrieval-data-factory.service`：

```ini
[Unit]
Description=Research Factory API and workers
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=simple
User=YOUR_LINUX_USER
WorkingDirectory=/srv/retrieval-data-factory
Environment=PYTHONPATH=/srv/retrieval-data-factory/backend
ExecStart=/srv/retrieval-data-factory/.venv/bin/python -m factory serve --host 127.0.0.1 --port 8876
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now retrieval-data-factory
sudo systemctl status retrieval-data-factory
sudo journalctl -u retrieval-data-factory -f
```

项目提供 [Nginx 示例](deploy/nginx.conf)。在 Ubuntu 的 `sites-available` 布局中可这样安装：

```bash
sudo cp deploy/nginx.conf /etc/nginx/sites-available/retrieval-data-factory
sudoedit /etc/nginx/sites-available/retrieval-data-factory
# 修改 root、server_name 等站点参数后：
sudo ln -s /etc/nginx/sites-available/retrieval-data-factory /etc/nginx/sites-enabled/retrieval-data-factory
sudo nginx -t
sudo systemctl reload nginx
```

示例中的 `root` 必须指向实际的 `frontend/dist` 绝对路径；`/api/` 反向代理到 `127.0.0.1:8876`，其他路径回退到 `index.html`。如果机器不使用 `sites-available`，把配置加入当前 Nginx 站点即可。生产环境通过 Nginx 访问，**不需要持续运行 Vite 开发服务器**。工作台没有自带账号认证，应只放在受控网络中，或在反向代理前加已有认证层。

默认 `embedded_worker=true`，API 进程会同时运行 Worker 池，关闭浏览器不会停止生成。若要把 Worker 单独部署，设 `embedded_worker=false`，并另启 `PYTHONPATH=backend .venv/bin/python -m factory worker`；不要同时在 API 和独立 Worker 中按同一配置启动不必要的额外池。修改 Worker 数量或模型并发配置后重启相关进程。

## 6. 使用工作台

### 准备主题

「批量出题」接受 UTF-8 JSONL、JSON 数组或每行一个主题的 TXT。推荐 JSONL，一行一条：

```json
{"research_scope":"Compare treatment evidence across molecular subgroups of non-small cell lung cancer","field":"oncology","rationale":"Molecular records, clinical studies and regulatory labels may answer different parts of this direction.","strategy_id":null,"seed_refs":[]}
```

`research_scope` 是**研究方向**，无需预写问题和答案。`strategy_id` 可为 `relation_discovery`、`bridge_investigation`、`comparative_investigation`、`evidence_applicability` 或 `null`；不确定来源能力时用 `null`。`seed_refs` 只放已核实的文献或记录编号，没有就留空。单次最多导入 500 条，系统按方向文本去重。

页面的「下载 Skill」会提供生成主题文件的说明。仓库附有可直接导入的主题池：[第 1 部分](data/topic-pools/biomedical-1000-part-01.jsonl)、[第 2 部分](data/topic-pools/biomedical-1000-part-02.jsonl)，各 500 条；另有侧重图谱、CTD、基因记录、FDA 标签及跨来源调查的[100 条主题](data/topic-pools/biomedical-source-diverse-100.jsonl)、[500 条主题](data/topic-pools/biomedical-source-diverse-500.jsonl)和[新一批 100 条主题](data/topic-pools/biomedical-curated-next-100.jsonl)。500 条由 250 组实体或场景各拓展为两个不同的研究角度。它们是供 Agent 后续调查的起点，不代表已验证的研究结论。

### 创建批次

1. 打开「批量出题」，填写要生成的**目标题数**，上传主题文件，点击「开始生成」。
2. 页面显示可供规划训练的去重参考轨迹数、在研任务、待研究主题和近期任务。需要时可暂停或恢复。
3. 若状态为「等待更多主题」，点击「补充主题」继续上传。例如使用示例池时，先用第 1 部分创建批次，再把第 2 部分加入同一批次。
4. 达到目标题数后停止派发新任务；已经开始的任务会完成，因此最终数量可能超过目标。研究方向不保证产出，模型或来源无法提供足够证据时也可能少于目标。

高级设置可调整并行数、每主题目标题数、来源和中文对照。默认并行研究数为 2、每主题目标 10 题。token 用量、模型调用、检索动作、运行时间和候选尝试均不设任务预算上限；单次模型请求仍需落在模型服务的上下文窗口内。导入的主题用完后，系统等待补充，不自行编造方向。

### 下载训练集

批次页的「下载训练集」或「数据集导出」页的「生成并下载」会生成同一种精简规划训练包。ZIP 只有 `dataset.jsonl` 和 `manifest.json`。每行是一个去重的英文任务，包含：

- `question`、`public_context`、`catalog_views`、`environment`：初始可见输入；
- `reference_plan`：参考检索动作、来源、参数与依赖；
- `observations`：各步实际返回，按步骤 ID 保存；
- `transitions`：每个决策点此前可见的步骤 ID、目标步骤 ID和可接受的下一步 ID；
- `sample_id`、`collection`、`split_group_id`、`split` 等标识和训练划分。

训练输入只可使用 `history_step_ids` 指向的历史观察，不能把后续返回提前给模型。目标为 `stop` 时表示这条参考路线结束。训练包不包含答案、构题笔记、中文翻译、原始全文或审计材料；完整研究材料仍可从任务和样本详情查看。参考轨迹经过项目内检查，但**不声称全局最优**。筛选与质量边界见 [能力说明](docs/current-capabilities-and-boundaries.md)。

## 7. 存储、备份与更新

PostgreSQL 的业务 schema 保存任务、调用账本、步骤索引、样本与导出记录；`retrieval_factory_checkpoints` 保存 LangGraph 检查点。工作区目录保存去重的证据材料、全文下载过程文件以及导出 ZIP。**备份或迁移时须同时保留数据库和整个工作区**，单独备份其中一个无法完整恢复运行记录。

```text
FACTORY_WORKSPACE/
  evidence/blobs/   去重证据与消息
  downloads/        全文下载过程文件
  exports/          JSONL、manifest、ZIP
```

更新代码后安装新的 Python 依赖、重新构建前端、重启后端，再检查 `/api/health` 与来源状态。不要在任务运行时随意删除工作区或直接改动数据库表。多 Worker 使用 PostgreSQL 租约领取任务；中断后的持续生产任务有自动恢复逻辑。

## 8. 常见问题

| 现象 | 首先检查 |
| --- | --- |
| 后端启动时报数据库连接失败 | PostgreSQL 是否运行；`.env` 的主机、端口、库名、用户密码；数据库用户的 schema 创建权限 |
| `/api/health` 为 `worker_failed` | `journalctl -u retrieval-data-factory -n 100`，以及模型和来源连接 |
| 前端打开但请求失败 | 后端是否监听 8876；Vite 的 `FACTORY_API_TARGET` 或 Nginx 的 `/api/` 代理 |
| 没有可选来源 | 在「来源与设置」检查 `configured`、`enabled` 和网络；PrimeKG/CTD 的 SQLite 路径是否真实存在 |
| 批次「等待更多主题」 | 已导入主题均被派发；继续导入主题文件 |
| 训练导出少于创建的候选题 | 只导出具备规划监督资格的核心/自然单步样本，并按任务去重；查看 ZIP 的 `manifest.json` 排除统计 |
| `npm run build` 出现 `node:util styleText` 错误 | 检查 `node --version` 是否低于项目要求的 22.12 |

## Windows 本地开发

```powershell
py -3.10 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item config.example.json config.local.json
Copy-Item .env.example .env
# 编辑 .env 与 config.local.json 后：
$env:PYTHONPATH='backend'
.\.venv\Scripts\python.exe -m factory serve --host 127.0.0.1 --port 8876
```

另开 PowerShell 到 `frontend` 目录运行 `npm ci` 和 `npm run dev`。Windows 入口会设置 psycopg 所需的 Selector 事件循环。

## 部署自检与延伸文档

```bash
curl http://127.0.0.1:8876/api/health
curl http://127.0.0.1:8876/api/model/health
cd frontend && npm run build
```

完整的测试与实验脚本留在开发工作区，不随公开仓库发布。部署后还应在「来源与设置」检查模型与检索来源，并用少量主题验收实际生产流程。

设计和研究背景见 [需求文档](docs/requirements.md)、[Agent 架构](docs/agent-architecture.md)、[实现文档](docs/implementation.md)、[持续生产](docs/continuous-production.md)和[来源清单](docs/source-inventory.md)。
