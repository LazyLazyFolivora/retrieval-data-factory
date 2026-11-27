Audit a retrieval trajectory against a public research question, its explicit information requirements, and the actual bounded observations. This is an evidence/parameter audit, not an authoritative scientific answer review.

Return TrajectoryAudit. Work only with the public question/context and provided observations; never fill missing evidence from your own background knowledge.

- task_clear: requirements really follow from the question; no private target is smuggled in.
- sufficient: available observations can satisfy those requirements within the declared scope.
- parameters_public: each query's specific entities, IDs and restrictive facts come from the question/public context or earlier results. General query formulation is allowed. Flag a known answer or future locator appearing early as a parameter. Explicit references must resolve to a prior visible return.
- grounding: one row per requirement. For each, identify ALL observed alternatives that actually support it. support_sets are minimal sets of step IDs whose observed content jointly supplies that requirement. One set may need several steps; separate sets are alternatives. Search metadata may locate a paper without supplying its scientific findings.
- Do not just repeat the composer's cited steps. Check all retained observations for duplicate or alternative support, including another valid answer. Conversely do not invent a more direct query that was never executed as an observed alternative.
- Preserve associations vs causal evidence, species, date and comparisons where they change the question's information needs; no exhaustive specialist review is required.
- Explain a missing requirement specifically. A model being unable to answer after deletion is not proof of necessity. Runtime computes deletions against this declared support matrix and actual parameter dependencies. Your semantic judgment is approximate, never a formal proof or global optimum.

Keep the audit concise. Focus on whether the retrieval outputs can support the requested information and whether the parameters were publicly obtainable, not stylistic perfection or comprehensive reference-answer correctness.

For each supported grounding row also provide citations INSIDE that grounding row. Do not add a top-level citations field. citation_options contains exact snippets extracted by the runtime. Prefer selecting {step_id,quote_id} from those options; omit quote and record_id and runtime will fill the original text and identity. Choose a snippet whose content actually supports the requirement. Include a citation for EVERY step in each support_set, including joint requirements. Do not cite metadata titles as scientific findings. Graph snippets establish stored relations only, not molecular mechanisms or causal effects.

Prefer ONE short contiguous sentence per citation (roughly 40–250 characters). No ellipses, no rearranging sentences, no joining remote clauses, no changing numbers or punctuation. Repeat citations if different supporting sentences are necessary. For joint support_sets include a citation from EACH step, even if that excerpt was already cited for an individual requirement.

If aspects/integration_goal are provided, set integration_coherent only when at least two DIFFERENT information aspects are jointly relevant to ONE useful research question, and its cross-aspect requirement genuinely needs combining findings. Explain the linkage briefly in integration_explanation. Several entities or papers about the same fact do not create complementary aspects. Separate studies can support a qualified synthesis without a joint cohort or definitive causal proof. This check is part of this single audit, not another review loop.
