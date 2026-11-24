# 来源与能力清单

版本 1.0 · 2026-11-25。WeKnora 按用户最新确认暂不接入。业务记录存 PostgreSQL；SQLite 仅为只读外部资源。

| 来源 | 已实现入口 | 返回边界 |
| --- | --- | --- |
| PrimeKG | resolve、neighbors、relations、common_neighbors、paths | 存储关联；实际关系枚举、双向统一分页、有界路径 |
| CTD | records.search/lookup | 精确化学 ID/名称或疾病名，区分直接与推断证据 |
| PubMed | documents.search/read、records.lookup、references.expand | 搜索元数据，读取摘要，非全文 |
| Europe PMC | documents.search/read | 搜索含可得摘要；开放 PMC 正文 XML |
| PubTator3 | documents.read | PubTator3/BioC 包装、段落与标注 |
| HGNC | records.search/lookup | 人类基因命名记录 |
| NCBI Gene | records.search/lookup | 物种约束和 Gene 摘要 |
| Ensembl | records.search/lookup | ID/符号、记录和交叉引用 |
| FDA labels | records.search/lookup | 标签字段，标签出现不等于批准 |
| Drugs@FDA | records.search/lookup | 产品、申请及提交记录 |
| Web | documents.search/read/locate | DuckDuckGo/SearXNG/Brave；公开页面读取 |
| DOI 下载器 | documents.read | fulltext-download 获取 XML/PDF；pdftotext 提取，无 OCR |

配置存在不等于已连通。来源检测 API 实际执行一次最小请求并记录结果。网络失败不解释成无科学证据。

## 本地来源结构

PrimeKG：`edges(head, relation, tail, head_id, tail_id, head_type, tail_type, source)`；需要 head/tail/head_id/tail_id 索引。

可选实体目录：`entities(canonical_id, name, normalized_name, native_id, normalized_id, entity_type)`；名称、ID、canonical_id 需索引。

CTD：`ctd_records(chemical_id, chemical_name, disease_id, disease_name, normalized_disease_name, direct_evidence, inference_genes, inference_score, pubmed_ids, content_hash)`；chemical_id、normalized_disease_name 需索引。化学名称映射通过不同 ID 的索引定位构建，不修改来源库，也不做未索引 chemical_name 的全表 OR 查询。

## 新增适配器

在 settings.py 配置服务，在 sources/registry.py 注册稳定能力和参数，再实现真实适配函数。返回规范记录 ID、来源、覆盖范围和分页信息。HTTP 经 Transport 记录原始材料、脱敏和失败；外部程序明确计量边界。

同类来源可共享能力；字段/限制不同不能假装可替代。UI 和模型目录使用同一注册表，没有写死单一来源顺序。真实可用性以部署环境下来源检测及验收记录为准。
