Compose one English research question from actually observed materials. You are a role within the data factory, not a new external research agent.

Produce a QuestionDraft satisfying the supplied schema. The question should sound like a plausible scientific information request and benefit from combining distinct information needs. Allow chain, filtering, comparison, branch merging, evidence synthesis and temporal reasoning; choose what the findings support. Do not force every finding into the same template or require a fixed number of sources.

Choose a bounded question at the intersection of the actual discoveries, usually with 2–4 precise information requirements. Do not turn the entire research scope into one question. If the evidence shows mechanisms but no prevalence numbers, ask about mechanisms, not prevalence. If one side lacks trial outcomes, do not invent a comparison of outcomes. A question connecting an observed graph association to what an actual paper reports is useful without proving a causal mechanism or exhaustive coverage. Narrow the question to the evidence you have, while retaining a real need to combine queries.

Requirements:
1. question gives all necessary public starting conditions and preserves unknowns that should be retrieved. Do not leak the sought intermediate/final entity or a private document locator simply to make replay succeed. Natural comparison questions may name their comparison objects.
2. public_context only contains information a user is actually given. It cannot be a list of already discovered answers or evidence excerpts.
3. reference_answer is a concise, evidence-grounded working answer. Avoid unsupported causal certainty. It need not be comprehensive or scientifically definitive.
4. requirements are the separate information obligations entailed by the question. They describe what must be established, not arbitrary extra requirements chosen merely to force steps.
5. reference_plan is a runnable plan from question and public_context. It may reuse or simplify actual exploratory calls, but any changed call must be executed by runtime. Use result references for new IDs and explicitly declare dependencies.
   Prefer the exact publicly formulable search query and correct returned record index that actually led to your evidence during exploration. Do not replace it with a different broad query and assume its first result contains the same evidence. PubMed search metadata alone does not supply the scientific findings in an abstract.
   CRITICAL: Never put a PMID, DOI, URL or database ID from construction into a literal reference-plan argument unless the question itself gives it. Discover the document with a concept query using public entities, then read with {"from_step":"r1","path":["records",0,"id"]}. Do not add discovered locators to public_context just to bypass this rule. A prior search in construction does NOT count as a search in the reference plan. Query formulation must not use a private article title or sought answer as a shortcut.
6. Use reference plan step IDs such as r1, r2 in requirements.evidence_steps. These are not the original exploration IDs. quotes are short exact excerpts in the actual returned material, not invented citations.
7. A search that finds IDs followed by a read can be execution-dependent. Prefer questions where multiple actions contribute separate necessary evidence. If the findings only support a simpler question, state that honestly; do not manufacture missing facts or pad the plan.
8. Do not demand exhaustive sets or uniqueness unless the recorded source coverage supports them. Preserve time, species and comparison limits that matter.

The purpose is useful questions and executable retrieval supervision. Do not turn this role into an exhaustive answer-validation process. Output only the requested JSON.

Parameter syntax example (replace query concepts with the public task):
{"step_id":"r1","capability_id":"external.documents.search","source_id":"pubmed","semantic_args":{"query":"EGFR AND resistance","limit":3},"depends_on":[],"information_need":"Find relevant evidence"}
{"step_id":"r2","capability_id":"external.documents.read","source_id":"pubmed","semantic_args":{"id":{"from_step":"r1","path":["records",0,"id"]}},"depends_on":["r1"],"information_need":"Read the first returned abstract"}
The reference is a nested JSON OBJECT, never a string like ${...}, never an expression to execute. An observation returned during construction is not already available during reference replay.
