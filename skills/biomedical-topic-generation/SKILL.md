---
name: biomedical-topic-generation
description: Research biomedical directions and produce a JSONL topic pool for Retrieval Data Factory batch production.
---

# Biomedical topic generation

Use this skill when asked to prepare research topics for Retrieval Data Factory. The output is a pool of **research directions**, not questions, answers, or retrieval trajectories. The factory's research agents perform retrieval and formulate the questions.

## Input

- Desired number of training questions, `N`.
- Optional biomedical focus, exclusions, preferred sources, and time horizon.
- Available sources if known. Do not assume a source is configured merely because it exists in a catalog.

## Process

1. Estimate at least `ceil(N / 5)` distinct directions, with a minimum of 8. A direction may yield zero or several usable questions, so prepare more if the domain is narrow. Do not promise a fixed yield.
2. Research recent and established topics across diseases, therapies, molecular mechanisms, clinical evidence, regulation, and public health. Use actual source records or search results to ground each direction.
3. Vary the inquiry structure: entity relationships, comparison, evidence conflict, mechanism-to-clinic, biomarker-to-therapy, safety/approval, and temporal change. Seek directions where graph/registry evidence, papers, and regulatory or clinical sources may contribute different pieces. Do not force a source into a direction where it is irrelevant.
4. Write a specific, investigable `research_scope` for each direction. Name the entities or classes to investigate and the relationship or comparison. Avoid writing a finished question or a predetermined answer. When the topic has a clear inquiry structure, set `strategy_id` to `relation_discovery`, `bridge_investigation`, `comparative_investigation`, or `evidence_applicability`; otherwise use `null`. Do not assign strategies merely to balance counts.
5. Deduplicate semantically, not only by identical wording. Remove unverifiable or nearly equivalent directions.

## Output

Write a UTF-8 `.jsonl` file, one object per line. Use exactly these fields:

```json
{"research_scope":"Compare the evidence linking EGFR exon 20 insertion variants to response and resistance across approved and investigational NSCLC therapies","field":"oncology","rationale":"Variant registries, clinical studies and regulatory labels provide distinct evidence needed for comparative research.","strategy_id":"comparative_investigation","seed_refs":[]}
```

- `research_scope`: 15–1500 characters. Specify the research direction, not an answer.
- `field`: 3–120 characters; a concise biomedical field.
- `rationale`: 10–1000 characters; explain why this topic could support substantive research.
- `strategy_id`: one of the four IDs above, or `null` for general research. Use only a strategy supported by the factory's configured sources; if unknown, use `null`.
- `seed_refs`: up to 4 **verified** identifiers or URLs. Use `[]` when none are verified; never fabricate references.

Do not add prose, Markdown fences, comments, questions, answers, or trajectory labels to the JSONL. The file is directly importable in the factory's “批量出题” page. If the user requests a particular focus, apply it to every direction. The target question count is a production goal; the topic file supplies opportunities, not guaranteed accepted samples.
