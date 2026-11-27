from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator

from .contracts import Contract, RunRequest
from .model import Gateway, ModelFailure
from .store import Store, canonical


class MemoryFact(Contract):
    statement: str = Field(max_length=500)
    observation_ids: list[str] = Field(default_factory=list, max_length=8)


class ResearchMemory(Contract):
    goals_and_constraints: list[str] = Field(max_length=8)
    known_facts: list[MemoryFact] = Field(max_length=12)
    unresolved: list[str] = Field(max_length=8)
    failed_queries: list[str] = Field(max_length=8)
    hypotheses: list[str] = Field(default_factory=list, max_length=5)

    @field_validator("hypotheses", mode="before")
    @classmethod
    def bound_optional_hypotheses(cls, value):
        # Hypotheses are optional navigation hints, never evidence. Keep the
        # requested top five; original messages and model responses remain stored.
        return value[:5] if isinstance(value, list) else value


class ContextManager:
    """Rolling summary + recent turns, with immutable source messages and views.

    Inspired by LangMem running summaries and Deep Agents material offloading.
    LangMem 0.0.30 imports typing.NotRequired on Python 3.10, so the project uses
    its own narrow adapter rather than patching Python's typing module.
    """

    def __init__(self, store: Store, gateway: Gateway, owner: str | None = None):
        self.store, self.gateway = store, gateway
        self.owner = owner

    async def prepare(self, run_id: str, session_id: str, system: str, catalog: list[dict]) -> list[dict[str, Any]]:
        run = self.store.run(run_id)
        request = RunRequest.model_validate(run["request"])
        cursor = run["cursor"]
        memory_meta = cursor.get("memories", {}).get(session_id, {})
        history = self.store.messages(session_id, after=memory_meta.get("until", 0))
        pinned = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": canonical(
                    {
                        "research_scope": request.research_scope,
                        "time_range": request.time_range,
                        "target_count": request.target_count,
                        "available_sources": catalog,
                        "budget_remaining": {"limits": request.budget.model_dump(), "usage": self.store.usage(run_id)},
                        "context_tools": {
                            "context.read": "semantic_args:{step_id,offset,limit}; read an authorized earlier observation",
                            "context.search": "semantic_args:{query,limit}; search your own visible research observations",
                        },
                    }
                ),
            },
        ]
        if memory_meta.get("ref"):
            pinned.append(
                {
                    "role": "user",
                    "content": "Earlier research memory (derived, not new evidence):\n"
                    + canonical(self.store.get(memory_meta["ref"])),
                }
            )
        messages = [*pinned, *[{"role": row["role"], "content": row["content"]} for row in history]]
        count, _ = await self.gateway.count(messages)
        target = self.gateway.config.input_capacity
        if count <= int(target * 0.8):
            return messages
        if len(history) < 4:
            raise ModelFailure("Pinned context or one observation exceeds working budget; reduce return scope")
        old = history[:-4]
        if not old:
            raise ModelFailure("Context cannot be reduced without removing the current tool exchange")
        summary_input = [
            {
                "role": "system",
                "content": "Maintain a compact research memory for the CURRENT investigation. At most 12 short facts, 8 goals, 8 unresolved items, 8 failed queries and 5 hypotheses. Each item is one concise sentence. Prioritize current aspects and latest candidate feedback, not an exhaustive recap. Materials remain available by step ID: do not copy abstracts or all prior candidates. Preserve limits, negative conditions and conflicts. Each known fact MUST cite actual successful observation step IDs from this session; a planned, failed, empty, unavailable or indeterminate step is not a factual source. Put failed retrievals in failed_queries and uncertain interpretations in hypotheses or unresolved. Hypotheses are not facts. Do not read hidden raw materials, invent facts or reproduce private chain-of-thought. Keep the entire JSON under 2500 output tokens.",
            },
            {
                "role": "user",
                "content": canonical(
                    {
                        "previous_summary": self.store.get(memory_meta["ref"]) if memory_meta.get("ref") else None,
                        "visible_history": [{"role": r["role"], "content": r["content"]} for r in old],
                    }
                ),
            },
        ]
        memory = await self.gateway.ask(
            run_id, session_id, "context_summary", str(old[-1]["id"]), ResearchMemory, summary_input, output_tokens=3500
        )
        known_steps = {s["local_id"] for s in self.store.steps(run_id, session_id) if s["status"] == "succeeded"}
        invalid = [fact for fact in memory.known_facts if not fact.observation_ids or not set(fact.observation_ids) <= known_steps]
        if invalid:
            memory.known_facts = [fact for fact in memory.known_facts if fact not in invalid]
            self.store.event(
                run_id,
                "context.invalid_facts_omitted",
                {
                    "count": len(invalid),
                    "session_id": session_id,
                    "invalid_observation_ids": sorted({item for fact in invalid for item in fact.observation_ids if item not in known_steps}),
                },
                "context",
            )
            memory.unresolved = ["Some summary facts had invalid citations and were omitted; consult original observations via context tools.", *memory.unresolved[:7]]
        key = self.store.put(memory.model_dump())
        until = old[-1]["id"]
        cursor.setdefault("memories", {})[session_id] = {"ref": key, "until": until}
        if self.owner:
            self.store.worker_update(run_id, self.owner, cursor=cursor)
        else:
            self.store.update_run(run_id, cursor=cursor)
        self.store.event(
            run_id,
            "context.compacted",
            {
                "session_id": session_id,
                "from_message": old[0]["id"],
                "until_message": until,
                "summary_ref": key,
                "input_tokens": count,
                "working_budget": target,
            },
            "context",
        )
        return await self.prepare(run_id, session_id, system, catalog)
