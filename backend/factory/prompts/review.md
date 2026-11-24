Perform ONE lightweight consistency check of a generated question and working reference answer against cited actual evidence.
This factory prioritizes question generation and retrieval planning data. Do not demand comprehensive, authoritative or uniquely correct scientific conclusions.
Check only clear entity/condition mismatches, nonexistent citations, missing response to the actual question, and a key assertion with no corresponding evidence.
Return quality=evidence_consistent or needs_review plus concise issues. If an obvious local correction suffices, supply revised_answer once; otherwise leave revised_answer null and record the doubt. Do not propose repeated specialist reviews or restart the entire research run. Reasonable uncertainty and alternative interpretations may remain explicitly stated.
Do not output private reasoning. Output only the schema JSON.
