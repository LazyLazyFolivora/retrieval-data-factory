# 实体核对与证据衔接：增量验收记录

日期：2026-11-25。分支：`feat/identity-evidence-orchestration`。

## 结论

功能接入完成；稳定产出有实质多来源依赖的题目这一质量目标尚未通过。不能把下面的代码测试通过称为数据质量验收通过。

现有 general 流程保留。新模式仅为手动新建研究中的可选策略，未修改现有持续生产配置。使用同一 Qwen3.6-FP8、实际查询和 Web API；所有验收在独立 PostgreSQL schema `retrieval_identity_acceptance` 中进行。

## 已实现

- `orchestration_mode=identity_evidence`：实体信息、文献、官方适用条件三类信息需求；仍共用原 Engine、工具、回放、预算及数据库。
- 结构化身份字段可作为原文证据；HGNC 按稳定 ID 去重并绑定搜索到后续查询的引用。
- 构造前拦截未观察的身份 ID；每项题目要求须映射到信息需求。
- 原有轨迹审核增加公开题面下的身份信息必要性判断，不新增审核阶段。三类信息须通过联合要求连接；单纯调用来源或追加 GeneID 不算成功。
- 该必要性判断是单次模型语义评估加原文定位，不是最优性或必要性的数学证明。
- 保存 `semantic_task` 私有监督与贡献报告；前端可看信息需求、依赖和来源贡献；公开规划输入不包含该私有监督。

## 真实试验

共 11 个任务，171 次模型调用、130 次语义工具调用，累计 2,897,910 tokens。包含不同开发版本、失败尝试及修正后的重试，不能视为同一版本的独立成功率实验。

| 序号 | Run ID | 状态 | 普通 core / auxiliary | 当时综合标记 | 模型调用 | tokens |
|---|---|---|---|---|---|---|
| 1 | `run_5e15b80727944ec58ebbf4e38306e530` | budget_exhausted | 0 / 0 | 0 | 31 | 662305 |
| 2 | `run_f6c40aeb4d184d1ebc36cb7990bf276e` | completed_with_gaps | 0 / 0 | 0 | 6 | 25196 |
| 3 | `run_e9b670c04469475eb8772616fd77a406` | completed | 1 / 0 | 1 | 11 | 131270 |
| 4 | `run_8b1b27a931b84ab98a2658ca90680113` | completed_with_gaps | 1 / 0 | 0 | 17 | 233844 |
| 5 | `run_a530072fe3cc4e1d9271450d17e00a90` | completed_with_gaps | 1 / 0 | 0 | 13 | 132496 |
| 6 | `run_713c77dfbf254cbcb7dad32c7fd10e0b` | completed | 1 / 0 | 1 | 10 | 151481 |
| 7 | `run_72a38bb209bf47678d010f5a47924f60` | completed_with_gaps | 1 / 0 | 0 | 17 | 275436 |
| 8 | `run_5d3f0e311132412d9634a43b94c75b1a` | completed_with_gaps | 1 / 0 | 0 | 14 | 100016 |
| 9 | `run_d7ed9f3c105b4b04a13dab689dfad81c` | completed_with_gaps | 1 / 0 | 0 | 23 | 578274 |
| 10 | `run_33bb33a0a1aa4c46844b9a373db85f69` | failed | 0 / 0 | 0 | 8 | 70231 |
| 11 | `run_83da61d25b6447098ff587b90cfa2334` | completed_with_gaps | 0 / 1 | 0 | 21 | 537361 |

第 3、6 个任务在早期规则下被标为合格，但人工复查发现身份信息可退化为背景填充；它们不能作为最终规则通过的证据。原始记录未重写。加入公开题面必要性判断后的第 7–11 个任务没有合格的 identity_evidence 综合题；其中第 10 个任务因上下文摘要引用错误失败。

失败模式已具体定位：

1. 生成器把研究范围中的生物学比较缩成临床适用范围问题；身份记录因此不再必要。
2. 部分回答把试验入选/排除标准写成批准范围，已在原有一次轻量检查中明确区分。
3. 研究阶段可能重复已有步骤 ID，或猜测数字身份 ID；已添加具体反馈与身份 ID 检查。
4. 审核曾返回 supported=true 但不给引文；新模式契约现在要求支持集合和引文。
5. 上下文压缩仍存在模型给出的摘要事实缺少有效步骤引用而失败的问题。本增量没有改写共用上下文模块。

因此不自动扩大生产，不以继续堆审核或强制调用来源代替题目设计。下一步应先验证“信息需求本身是否能由各来源提供独有的、被题面要求的信息”，尤其避免把“身份核对”用于标签已自包含身份的信息任务；随后再评估生产吞吐。

## 工程验证

- Python 回归：112 项通过（包含新增 13 项策略测试）。
- 前端 TypeScript 检查和 Vite 构建通过。
- 浏览器：9 项通过，包括旧后端不提交未知字段、新后端选择策略、现有生产界面与导出入口。Windows 下原 Playwright webServer 清理会挂起；使用同一用例、现有验收前端和无 webServer 的临时配置完成测试，退出码 0。
- 已用真实 Web 导出接口验证：semantic_task 保留在数据集，learning_views 的公开输入字段不包含它；导出编号 `export_b5420ca5827f401d9f2be0ffde7d8cb3`。该导出仅作接口验收，非质量合格训练集。
- Python、前端及贡献规则复核完成；未发现未修复的 P1/P2。

## 查看与复现

当前验收前端：http://127.0.0.1:5197/ 。独立后端：http://127.0.0.1:8877/api/docs 。原服务 8876 继续运行。

新建研究选择“实体核对与证据衔接”；默认仍是“通用综合研究”。只允许 integrative + direct，避免与其他实验组合混用。

请求示例（按实际预算调整）：

```json
{
  "research_scope": "Investigate related molecular targets, clinical evidence and regulatory scope",
  "research_mode": "integrative",
  "orchestration_mode": "identity_evidence",
  "target_count": 1,
  "translate": false,
  "source_ids": ["ncbi_gene", "pubmed", "fda_labels", "fda_approvals"]
}
```

本地原始验收记录：`workspace/identity-acceptance-results.json`；完整任务、模型调用、工具观察和样本保存在上述独立数据库 schema 与 `workspace/identity-acceptance`。这些运行产物未提交到 Git。
