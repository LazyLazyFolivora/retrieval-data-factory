# 100 题参考轨迹的动作选择器实验

日期：2026-11-26。使用生产计划 `production_1503e431fb15417aa10ec9026783c245` 导出的英文 102 题、681 条状态—动作记录。数据文件为 `workspace/exports/export_9e39fb34e6024fba99e5853527966bcb/dataset.jsonl`。本实验把它们视为可学习的参考操作序列，不要求证明全局最优。

## 输入、标签与切分

输入是公开题目、可用来源目录、环境，以及当前时刻之前已执行的动作、参数、状态和观察。训练状态现在明确包含历史动作的能力、来源和参数；未来动作、未来观察与答案不进入输入。标签是下一步的能力和来源，另有停止动作。参数模板复制单独评估，不作为可执行参数生成器。

交叉验证按完整研究任务隔离，并合并导出时识别的近似题分组；一个任务的全部题目和它们的全部步骤都在同一折。得到 31 个隔离组、5 折。该切分比只按近似题分组更严格，但仍不是独立外部测试集。

| 训练目标 | 下一动作精确匹配 | 任一参考可执行动作 | 来源切换点精确匹配 | 整条序列均在参考可执行集合内 |
| --- | ---: | ---: | ---: | ---: |
| 多数类基线 | 36.1% | 58.4% | 32.8% | 0% |
| 可执行动作集合损失 | 52.9% | 78.9% | 26.6% | 23.5% |
| 实际下一动作损失 | 54.3% | 66.4% | 17.2% | 8.8% |

来源切换点共 64 个。集合损失下来源类别整体准确率 71.4%，多数来源基线 64.8%；但 FDA labels 的 71 个来源标签仅约 9.9% 被预测为 FDA labels。`external.records.search|fda_labels` 64 个动作仅 7 个精确命中。模型主要学到了 PubMed 搜索／读取的节奏，对跨来源切换仍不可靠。实际下一动作损失能提高 FDA 检索动作命中率，但整体参考可执行集合表现下降，尚不能据此选定上线目标。

参数模板复制在按任务隔离的评估中精确匹配率为 **0%**。因此当前模型只用于能力＋来源类别诊断，不能独立构造可执行查询，也没有证明能减少真实系统中的 LLM 调用。现有参考轨迹中 PubMed 步骤 441、FDA labels 71、PrimeKG 55，其他来源合计 12；类别不平衡与题目量都限制了来源泛化。

完整数据拟合出的诊断模型保存在 `workspace/pilot-100-20261126/action-selector-baseline.json`（约 1.2 MB）。在本机对 681 个公开状态逐个预测，单次动作类别推理中位数 0.65 ms、95 分位数 2.12 ms；该计时不包含检索、参数生成和服务部署。结构化历史特征的探索性对照把来源切换点命中率提高到 43.8%，但 FDA 检索仍为 0，且在同一批数据上探索，未纳入正式基线。

## 复现

在项目根目录、项目虚拟环境下：

```powershell
$env:PYTHONPATH='backend'
.\.venv\Scripts\python.exe scripts\train_planner_baseline.py workspace\exports\export_9e39fb34e6024fba99e5853527966bcb\dataset.jsonl --reference --holdout-scope --model-output workspace\pilot-100-20261126\action-selector-baseline.json --output workspace\pilot-100-20261126\baseline-scope-ready.json
.\.venv\Scripts\python.exe scripts\train_planner_baseline.py workspace\exports\export_9e39fb34e6024fba99e5853527966bcb\dataset.jsonl --reference --holdout-scope --exact-target --output workspace\pilot-100-20261126\baseline-scope-exact.json
```

下一步应增加非 PubMed 来源的参考序列，并把参数构造作为独立的学习或确定性编译任务评估。上线前还需在留出的研究方向上测试多轮闭环，包括失败后恢复与停止判断；单步交叉验证不能代替该测试。
