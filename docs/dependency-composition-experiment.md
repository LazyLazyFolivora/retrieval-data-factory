# 证据依赖优先构题：固定材料对照

日期：2026-11-25。目标与决策规则见[数据集路线](evidence-dependent-dataset-roadmap.md)。本轮只检验构题阶段，没有重新检索、没有运行完整回放审核，也没有把候选加入训练集。

勘误：本轮只有四个已知失败案例、每案一次，不能据此判断方法的稳定效果。2026-11-26 已按[预注册协议](dependency-composition-expanded-protocol.md)扩展至 20 个独立任务并重复运行；数据准备中的动作依赖问题也已识别并更正。后续判断请以[扩展结果](dependency-composition-expanded-results.md)为准。

## 本轮实现

新增独立实验路径 `dependency_first`，没有改生产默认 `direct`。程序从真实观察生成稳定的原文片段 ID、材料身份与来源；第一次模型调用选择 2–6 个片段并说明公开起点、待查信息和联合操作；第二次调用只根据选中的片段及其记录上下文写题和工作答案。程序拒绝未知/重复片段、同一材料被当作两个独立材料，以及生成题引用选证范围外的步骤。来源数量和联合要求只做诊断，不把结构检查说成语义证明。

同一输入另外运行 `direct`，并对 direct 初稿做一次现有的证据约束 `revise_once`。三种方式都使用项目配置的 Qwen3.6-FP8、温度 0.25、每次输出上限 8192，关闭格式修复。每个案例每种方式一次尝试；失败也保留。`revise_once` 的成本包含 direct 初稿。

固定语料来自先前真实 Web 运行的四条失败案例，均使用本地保存的实际观察，不传入旧题、旧答案、私有 blueprint 或旧审核结论。四案的可见内容步骤分别为 3、5、7、3；合计出现 PrimeKG、PubMed 和 FDA 标签，单案无步骤因证据包字节上限被省略。它们是**故意挑选的失败诊断案例**，不是随机样本，不能用于估计总体成功率。

| 案例 | 实际观察来源 | 原失败焦点 |
| --- | --- | --- |
| `1e079c76` | FDA 标签、PrimeKG、PubMed | 题面提前说出图谱关系与适应证；旧审核漏判 |
| `50c64551` | FDA 标签、PubMed | 监管依据与试验/真实世界结果的联合价值，题面仍泄漏关键发现 |
| `773e8965` | FDA 标签、PubMed | 试验名的查询依据不清，标签只覆盖部分对象 |
| `be6d5d19` | PrimeKG、PubMed | 预设图谱关系，文献没有证明直接连接 |

运行命令与原始结果路径：

```powershell
.venv/Scripts/python.exe scripts/build_dependency_corpus.py `
  --samples workspace/handoff-acceptance/sample_1e079c76b1074e5cc19fe94e.json `
            workspace/handoff-acceptance/sample_50c6455112146a014427a3f2.json `
            workspace/handoff-acceptance/sample_773e89655ead04ec2ff34368.json `
            workspace/handoff-acceptance/sample_be6d5d1913e7ac222f5535df.json `
  --output workspace/dependency-corpus-v1.json

$env:PYTHONPATH='backend'
.venv/Scripts/python.exe -m factory.evaluate_composition `
  --corpus workspace/dependency-corpus-v1.json `
  --output workspace/dependency-comparison-v2.json `
  --repeats 1 --protocol dependency

.venv/Scripts/python.exe scripts/summarize_dependency_experiment.py `
  --corpus workspace/dependency-corpus-v1.json `
  --result workspace/dependency-comparison-v2.json `
  --output workspace/dependency-summary-v1.json
```

输出路径使用排他创建，不覆盖旧实验。第一次启动误把实验模式直接写进生产 `RunRequest.composition_mode`，被枚举校验拒绝；修正后使用合法 `direct` 记录诊断任务，并在实验行中单独标注 `dependency_first`。首次失败文件 `workspace/dependency-comparison-v1.json` 只含未完成的诊断头，不参与下表。`v2` 完整结束。

## 确定性结果

| 方式 | 题目/尝试 | 选择了至少两类来源 | 声明了跨来源联合要求 | 模型调用 | 总 tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| direct | 4/4 | 2/4 | 2/4 | 4 | 40,991 |
| revise_once（含初稿） | 4/4 | 2/4 | 2/4 | 8 | 82,978 |
| dependency_first | 4/4 | 2/4 | 0/4 | 8 | 56,617 |

三组均可编译为记录过的动作路径，现有字面定位符检查均未发现私有 ID。这个检查不识别所有自然语言查询词的来历；不能据此断言具体试验名已经从公开问题或先前观察中获得。逐项原文匹配探针还在 direct、revise_once、dependency_first 分别找到 5、4、3 处候选引用无法在其声明的步骤中按当前规则定位。这里记录为引用问题，未擅自补写或计作语义合格。跨来源联合要求也是模型声明的结构字段，不能证明材料真的必要。

## 逐题查看

| 案例 | dependency_first 的题目与路线 | 本轮判断 |
| --- | --- | --- |
| `1e079c76` | 题面只问 sulfasalazine 对 IKK/NF-κB 的分子机制，却把 FDA 适应证和图谱邻居也列成回答要求；答案还对 IKK 亚型与编码关系作了需要复核的合并表述 | 三来源被选中，但联合目的没有进入公开问题；不能拿它训练“必须查 FDA 和图谱” |
| `50c64551` | 问 eteplirsen 的监管适应证、dystrophin 与临床获益的差异、真实世界结果；轨迹用了 FDA 与 PubMed | 有研究价值的雏形，但题面直接说出“dystrophin 产生与临床结局存在差异”，其中一项待查发现已成为前提；未声明联合要求，不能直接入库 |
| `773e8965` | 问 semaglutide/HFpEF 与 liraglutide/HFrEF 的试验结果差异；只选 PubMed | 比较题可以成立，但本轮没有 FDA 标签职责；属于单来源多文献候选，不是目标跨来源题 |
| `be6d5d19` | 问 PD 血清 IL-6/TNF-α 与症状严重度；只选 PubMed | 避开了原来的无证据图谱连接，但也变成普通文献问题；不能算综合来源产率改善 |

同一组材料的 direct/revise_once 也没有达到可直接训练的标准：`1e079c76` 的题面提前列出 IKBKB/ABCC2 关系；`50c64551` 的题面提前给出加速批准依据或临床效益缺口；`773e8965` 与 `be6d5d19` 本来就主要依赖文献。一次修订未改变这组案例的来源结构。这些是对题面、要求和材料的本轮逐题检查，并非独立临床专家评审。

## 结论与下一步

这轮**没有证据支持切换默认生产方法**。新方法较 direct 多用约 38% tokens，四案没有一题在声明的要求中形成跨来源联合依赖。它在两个案例中没有硬接 FDA/图谱材料；这提示当前材料组合的互补性可能不足，但尚未证明材料中不存在可用连接。对另两案，模型选择了多个来源，仍没有把联合信息需求写进公开题目。先选片段只是固定出处，不能自动创造信息依赖。

下一轮若继续，应优先检验**研究阶段能否先找到有真实桥接变量或共同评价标准的材料组合**：固定公开研究意图，记录每个来源提供的候选、筛选条件或适用边界；只有实际材料之间能成立联合操作，才交给构题。对已经有真实关系的少数材料另做对照，以区分“方法无效”与“输入组合不可用”。在出现高质量候选前，不启动新 Web 批量生产，也不扩大训练集。题面泄漏与单来源捷径还需在完整路线回放中复核，不能用本轮结构字段替代。

## 验证边界

- 新增局部测试覆盖片段身份、镜像材料去重、超范围步骤拒绝和两阶段实际调用。
- 对照只运行构题和计划编译，没有解题 Agent 决策、工具重放、完整审核或人工医学金标准。
- 四案均来自已知失败池，每案只试一次；上表是诊断观察，不是稳定产率或统计显著性结论。
- 本地原始语料与结果在忽略提交的 `workspace/`；跨机器复现需要另行提供这些真实材料快照。代码、提示词和汇总脚本随项目保存。
